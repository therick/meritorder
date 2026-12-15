# 096. A team lead's keys are for people already on their team

**Status:** Accepted

## Context
A lead could issue a key for any id without a record: static-key holders, the bootstrap admin, and SSO people before
first sign-in. The admin's static key then became a user's on the lead's team, and an SSO id's key acted as that person
once they signed in.

## Decision
A lead issues keys for themselves and for people whose record already has their team and the user role; everyone else
needs an admin, with one refusal that doesn't say why. An id in the config file is checked against the file too. A
lead's key for someone else is marked `issued_by_lead` and works only while that person is on the team. A record made
for a static-key holder takes the file's team and role. Batches and files belong to their maker on the team they were
made for. To add someone new, a lead invites them by email or they sign in once.

**Rejected:**
- Issuing for unknown ids and only marking them: the lead holds a working key in a stranger's name.
- Binding every key to its issuing team: moving someone would end their login keys.
