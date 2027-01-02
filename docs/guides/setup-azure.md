# Set up on Azure

From an Azure subscription to a first answer through Entra sign-in, with one recommended choice at each step and a check
after it. Then go on with [Roll out to a company](enterprise-rollout.md), which covers terms, limits and the pilot.

> [!WARNING]
> **Nobody has done this on a real AKS cluster yet.** The chart renders and validates with these values. Use a test
> subscription, and expect to adjust something.

**You need:** rights to create resources and role assignments in one resource group, someone who can create an Entra
application, two DNS names (`llm.corp.example.com` inside, `llm-scim.example.com` on the internet), and `az`, `kubectl` and
`helm`. In Foundry, deploy the Claude models you want and **ask for quota now**: it can take days.

## 1. Create the services

| Service | Choose |
|---|---|
| AKS | With `--enable-oidc-issuer --enable-workload-identity`, in your company network |
| Azure Database for PostgreSQL | Flexible server, General Purpose, zone-redundant, 35 days of backups. A database named `meritorder` |
| Azure Managed Redis | **Non-clustered** policy, high availability on, persistence off, **access keys on** |
| Key Vault | With [External Secrets Operator](https://external-secrets.io) on the cluster |
| Container Registry | Attached to the cluster (`az aks update --attach-acr`) |
| Gateway | The application routing add-on's Gateway API, or Application Gateway for Containers |

Why these: [Azure](deployment.md#azure-aks). Some defaults don't work, such as the clustered Redis policy.

**Check:** `kubectl get nodes` lists your nodes as `Ready`.

## 2. Build the image

There is no published release yet, so build it into your registry:

```bash
git clone https://github.com/therick/meritorder && cd meritorder
az acr build --registry <registry> --image meritorder:0.1.0 .
```

**Check:** `az acr repository show-tags --name <registry> --repository meritorder` lists `0.1.0`.

## 3. Create the Entra application

Follow [Signing in with Entra](access-and-budgets.md#signing-in-with-entra). You need these four things from it:

1. The application (client) ID and the tenant ID.
2. Under **Web**, the redirect URI `https://llm.corp.example.com/auth/sso/callback`, and a client secret.
3. The groups claim, and **Assignment required: Yes** with your pilot group assigned.
4. The object IDs of two groups: the pilot's people, and its admins.

**Check:** the group appears under Enterprise applications → your app → Users and groups.

## 4. Put the secrets in Key Vault

Write each value to a file first, so it doesn't stay in your shell's history:

```bash
az keyvault secret set --vault-name <vault> --name meritorder-database-url --file database-url.txt
```

| Secret | Value |
|---|---|
| `meritorder-database-url` | The Postgres address, [in this form](deployment.md#azure-aks) |
| `meritorder-redis-url` | The Redis address, starting with `rediss://` |
| `meritorder-oidc-client-secret` | The client secret from step 3 |
| `meritorder-auth-key`, `meritorder-metrics-token`, `meritorder-scim-token` | Each its own `openssl rand -hex 32` |

Delete the files afterwards. No file may end with a line break: write them with `printf '%s'`.

**Check:** `az keyvault secret list --vault-name <vault> --query '[].name'` shows all six. Key Vault's
[secret store](deployment.md#cloud-secret-stores) reports `Ready` in `kubectl get clustersecretstore`.

## 5. Let it use Foundry without a key

```bash
az identity create --name meritorder --resource-group <group>
az identity federated-credential create --name meritorder --identity-name meritorder --resource-group <group> \
  --issuer "$(az aks show --name <cluster> --resource-group <group> --query oidcIssuerProfile.issuerUrl -o tsv)" \
  --subject system:serviceaccount:meritorder:mo-meritorder --audience api://AzureADTokenExchange
az role assignment create --role "Cognitive Services User" --scope <the Foundry resource's ID> \
  --assignee "$(az identity show --name meritorder --resource-group <group> --query clientId -o tsv)"
```

**Check:** `az role assignment list --scope <the Foundry resource's ID> -o table` lists it.

## 6. Install

1. Copy `deploy/azure/values.yaml` to `values.yaml` and fill in everything in `<angle brackets>`, with your own host names.
2. Set the image: `image: {repository: <registry>.azurecr.io/meritorder, tag: "0.1.0"}`.
3. Copy `config/meritorder.yaml` to `meritorder.yaml`, and change these parts:

```yaml
backends:
  foundry-claude:
    auth: {type: azure_ad, scope: "https://ai.azure.com/.default"}   # instead of the key
auth:
  oidc:
    team_from_groups: {"<the pilot group's object ID>": default}
    role_from_groups: {"<the admin group's object ID>": admin}
safeguards:
  org_budget_usd_month: 500
```

Change the lines that are there; don't add a second `backends:` or `auth:`. Then:

```bash
helm upgrade --install mo charts/meritorder -n meritorder --create-namespace \
  -f values.yaml --set-file configFiles."meritorder\.yaml"=meritorder.yaml
```

**Check:** `curl https://llm.corp.example.com/readyz` says `"status":"ok"`, and this lists your Foundry models as ready:

```bash
kubectl -n meritorder exec deploy/mo-meritorder-gateway -- meritorder check
```

## 7. Sign in, and make an emergency account

1. Open `https://llm.corp.example.com` and sign in with Microsoft, as someone in the admin group.
2. Make an account for the day Entra is down. It asks for a password:

```bash
kubectl -n meritorder exec -it deploy/mo-meritorder-gateway -- \
  meritorder accounts create break.glass@example.com --role admin
```

3. Sign in with it in a private window, turn on two-factor, sign out, and sign in again with a code. Put the password and
   the recovery codes in your vault.

**Check:** both accounts see the **Config** page.

## 8. Get a first answer

```bash
uv tool install git+https://github.com/therick/meritorder
meritorder login --gateway https://llm.corp.example.com
meritorder setup claude-code --config-dir ~/.claude-meritorder
CLAUDE_CONFIG_DIR=~/.claude-meritorder claude
```

**Check:** Claude Code answers, and **Reports → Requests** shows your name and the cost. Then ask for something that takes more
than five minutes: if it's cut off, fix the [timeouts](deployment.md#timeouts-on-azure).

## Next

1. [SCIM](access-and-budgets.md#scim-provisioning), so someone who leaves the company is out here too.
2. **Config → Help page:** your company's name and who to ask. Then `/help` is [the link to send around](help-page.md).
3. [Roll out to a company](enterprise-rollout.md), from step 3: close the other ways in, set limits, and run the pilot.
