# Set up on one server

From an empty Linux server to a first answer with HTTPS, sign-in and a spending limit. Each step ends with a check: go on
only when it passes. For a trial or a small team. For a company, use [Azure](setup-azure.md) or [Kubernetes](deployment.md).

**You need:** a server with [Docker](https://docs.docker.com/engine/install/) and 4 GB of memory or more, a name that points to
it (`llm.example.com` below), ports 80 and 443 open, and a key from one provider.
[OpenRouter](https://openrouter.ai/settings/keys) reaches the most models with one key.

## 1. Get it and write the settings

```bash
git clone --branch v0.1.1 https://github.com/therick/meritorder && cd meritorder
cp .env.example .env && chmod 600 .env
openssl rand -hex 24       # for MERITORDER_DEV_KEY
openssl rand -base64 32    # for MERITORDER_AUTH_KEY
```

Fill in these lines in `.env`. Three of them start with `#`: remove it.

```bash
MERITORDER_DEV_KEY=<the first value>        # an admin key for setting up; step 6 removes it
MERITORDER_AUTH_KEY=<the second value>      # protects two-factor sign-in
MERITORDER_ORG_BUDGET_USD=50                # requests are refused past this much a month
OPENROUTER_API_KEY=<your key>
MERITORDER_PUBLIC_URL=https://llm.example.com
MERITORDER_DOMAIN=llm.example.com
FORWARDED_ALLOW_IPS=*                       # safe while MERITORDER_BIND stays 127.0.0.1: only the HTTPS proxy gets in
```

**Check:** `grep '^[A-Z].*<' .env` prints nothing: no placeholder is left.

## 2. Start it

```bash
docker compose --profile tls up -d
```

The first time takes a few minutes. Caddy gets the HTTPS certificate by itself.

**Check:** `curl https://llm.example.com/readyz` says `"status":"ok"`.

## 3. Make your account

```bash
docker compose exec gateway meritorder accounts create you@example.com --role admin
```

It asks for a password.

**Check:** sign in at `https://llm.example.com`. You see the **Config** page in the menu. Then turn on two-factor sign-in
from the menu with your name.

## 4. Get a first answer

```bash
docker compose exec gateway meritorder check     # which providers have a key, and their models
curl https://llm.example.com/v1/chat/completions \
  -H "authorization: Bearer <MERITORDER_DEV_KEY>" -H "content-type: application/json" \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Say hello"}]}'
```

**Check:** the answer comes from a real model, and the console's **Reports → Requests** shows it with its cost. An answer
that starts with `[mock-small]` means no provider key was found.

## 5. Bring in people

1. **Config → Help page:** your company's name and who to ask. Save.
2. **People:** invite each person. You get a link to send them, where they choose a password.
3. Send them the link and `https://llm.example.com/help`, which [has everything else they need](help-page.md).

**Check:** do it yourself first, as a second person, on a laptop that has never used it.

To use your company's sign-in instead of passwords: [Entra](access-and-budgets.md#signing-in-with-entra),
[Google](access-and-budgets.md#signing-in-with-google).

## 6. Close the setup key and make backups

Empty `MERITORDER_DEV_KEY=` in `.env`, then:

```bash
docker compose --profile tls up -d --force-recreate gateway worker
docker compose exec -T postgres pg_dump -U meritorder -Fc meritorder > meritorder-$(date +%F).dump
```

Run the second line every night, and keep the files and a copy of `.env` on another machine.

**Check:** the request from step 4 now gets a `401`.

## Later

| To | Do |
|---|---|
| Update | Make a backup, read the [changelog](../../CHANGELOG.md), then `git fetch --tags && git checkout v<new version> && docker compose --profile tls up -d --build` |
| Set limits | [Budgets](access-and-budgets.md#budgets), for the organization, a team or a person |
| Stop something at once | **Controls → Stop something** ([kill switches](security.md#kill-switches)) |
| Find out what went wrong | `docker compose logs --since 10m gateway`, and [Operations](operations.md#when-something-fails) |
| Move to several servers | [Deployment](deployment.md): Kubernetes with managed Postgres and Redis |
