# Deployment

The hub runs as one pod in namespace `apps`, deployed by Flux from this repository's `k8s/` directory. The Flux objects, the Secret and the tunnel route live in the `doemefu/homelab` repository ([doemefu/homelab#177](https://github.com/doemefu/homelab/issues/177)).

## Manifests

| File | Content |
|------|---------|
| `k8s/deployment.yaml` | Deployment `mcp-hub`: 1 replica, `RollingUpdate` with `maxSurge: 0` / `maxUnavailable: 1` (see Operations, "Rollout strategy"), uid/gid 10001, read-only root filesystem, all capabilities dropped, `RuntimeDefault` seccomp, no service-account token, probes on port 8084, Secret `mcp-hub-secrets` mounted as a whole volume at `/etc/mcp-hub/secrets` (`defaultMode: 0400`), `emptyDir` at `/tmp` |
| `k8s/service.yaml` | ClusterIP Service `mcp-hub`: ports `8083` (`mcp`) and `8084` (`internal`) |
| `k8s/kustomization.yaml` | Lists both |

Resources are estimates (requests 50m / 128Mi, limits 1 CPU / 320Mi, gate: cgroup `memory.peak` ≤ 290 MiB and `oom_kill` 0, see Resources below); confirm with `kubectl top` after the first deploy. The manifests pass the policies in `doemefu/homelab` `policy/kubernetes/` (`conftest`, see the `## Commands` section of `CLAUDE.md`).

## Image

- `ghcr.io/doemefu/homelab-mcp-hub`, built by `.github/workflows/build.yml` on every push to `main` (except `k8s/**` changes).
- Native builds on `ubuntu-24.04` (amd64) and `ubuntu-24.04-arm` (arm64), pushed by digest and merged into one multi-arch index; the merge job refuses a partial index and verifies both platforms.
- Tags: the short commit SHA and `main-YYYYMMDDTHHmmss` (Flux policy `^main-[0-9]{8}T[0-9]{6}$`). No `latest`.
- Base images pinned by tag and index digest; the app runs from source (`PYTHONPATH=/app/src`, `python -m mcp_hub`) as uid 10001.

## Bootstrap sequence

1. Merge the bootstrap pull request; the first `Build and Push` run on `main` publishes the first image.
2. Owner: GitHub → Packages → `homelab-mcp-hub` → visibility **Public**; confirm it is linked to this repository.
3. Owner: add the required status checks (`lint-and-test`, `image-smoke`, `providers`, `Analyze (python)`) and the CodeQL rule to the ruleset `main` (done: the ruleset requires all four checks).
4. Owner: create a write deploy key for this repository and the Secret `mcp-hub-flux-auth` in `flux-system` (private key never through chat).
5. `doemefu/homelab` platform pull request (WP6): Flux bundle `cluster/apps/mcp-hub/`, playbook 59 writes Secret `mcp-hub-secrets` (`accounts.json`, `allowed-subjects`, credential keys).
6. Flux replaces the placeholder image tag in `k8s/deployment.yaml` (it was never built) with the newest `main-<ts>` tag and pushes an image-update commit to `main`. The ruleset `main` requires pull requests, with bypass for the admin role only; that first Flux commit proves the push works. If image automation reports a rejected push, the owner adds the deploy key as a bypass actor.
7. The tunnel route for `mcp.furchert.ch` → port 8083 is merged last, after the hub is Ready.

## Operations

**Rollout strategy.** `RollingUpdate` with `maxSurge: 0` / `maxUnavailable: 1` (#133): the old pod starts terminating before the new one is created, so every rollout costs the new pod's start-up time as downtime. Unlike `Recreate`, a rollout does not wait for a pod that is stuck `Terminating` on a dead node. It is no guarantee of a single pod: Kubernetes does not wait for the old process to exit, so two pods can overlap, normally for seconds, and until the node returns when a node is cut off but keeps running. Rotation of the refresh token stays safe through the row lock on the token row (spec 080 §6.3); a call that waits more than 5 s for that lock fails once with `upstream_error`. The back-off after a provider's 429 and the per-account connection limits are per process, so during an overlap each pod applies its own. Before going back to `Recreate`, run a server-side dry run: the API server rejects `Recreate` while a `rollingUpdate` block remains on the live object (seen in doemefu/homelab-device-service#113).

**Registry changes.** `accounts.json` is read only at start-up. The old pod is stopped before the new one is ready, and an invalid registry makes the new pod exit with code 2 and one `startup_failed` line (it restarts until the registry is fixed), which would take every account down. So, after the Secret changes, **always run the registry check before deleting the pod** (spec 080 §9.6, D66), with the hash computed from the Secret's own `accounts.json`:

```bash
S=$(kubectl -n apps get secret mcp-hub-secrets -o jsonpath='{.data.accounts\.json}' | base64 -d | shasum -a 256 | cut -c1-12)
kubectl -n apps exec deploy/mcp-hub -c mcp-hub -- mcp-hub check-registry --expect-sha "$S"; echo "exit $?"
kubectl -n apps delete pod -l app=mcp-hub   # only after exit 0
```

`check-registry` exit codes: 0 every check passed; 1 a check failed (`registry error <path>: <type>`, `… missing <key>`, `key invalid`, `token unreachable`, or "not the expected one yet": the kubelet has not refreshed the volume — wait a minute and run it again); 2 usage or configuration error. A token state `none` (no login yet) is not a failure. Output lines are listed in INTERFACES.md §7.

**Own addresses (owner, optional).** `mail.own_addresses_ref` names a credential file with the owner's own addresses of a mail account (spec 080 §8.2, D70). Order, because an older hub rejects the unknown registry field and does not start (R36): first an image with this field runs in the cluster (`kubectl -n apps get pod -l app=mcp-hub` shows the new image); only then add the files (for example `icloud-own-addresses`) to `mcp_hub_credentials` and `mail.own_addresses_ref` to the registry in SOPS (the owner edits SOPS); then playbook 59, `mcp-hub check-registry --expect-sha …` (it prints `account <id> own_addresses=<n>`; `invalid` means a missing or malformed file, which does not fail the check or disable the account), and the pod deletion (D51, D66). A changed address list later needs only playbook 59: the file is read on every use.

**Kill switch** (spec §4.6 layer L2, two steps; owner go, because both change the cluster or SOPS):

1. Immediately:

   ```bash
   kubectl -n apps patch secret mcp-hub-secrets --type merge -p '{"stringData":{"allowed-subjects":""}}'
   kubectl -n apps delete pod -l app=mcp-hub
   ```

   The new pod reads the empty file at start-up and rejects every token (target: at most 2 minutes from the patch to the first refused call). The pod deletion also closes any open `GET /mcp` stream. If the deletion is skipped, the running pod still rejects every token once the empty file reaches it and is re-read (at most every 60 s): this is the backstop.
2. Then set `mcp_hub_allowed_subjects: []` in SOPS in the `doemefu/homelab` repository. **Until this is done, any playbook-59 run rewrites the Secret from SOPS and restores access.**

Re-enabling reverses both steps (SOPS first, then playbook 59 or a patch). The full incident runbook is in `DEPLOYMENT.md` of the `doemefu/homelab` repository (section "mcp-hub incident runbook").

**Signing-key revocation.** The hub caches auth-service's signing keys and re-reads them at most every hour; a key that auth-service withdraws stops being accepted at the hub within 1 hour, or immediately after `kubectl -n apps delete pod -l app=mcp-hub`.

**Resources.** The container's CPU limit is 1 core: calendar expansion is single-threaded and CPU-bound, and at 500m one busy worker would run at half speed in wall time (5 s expansion budget, 20 s call timeout). Memory limit 320 Mi (raised from 256 Mi on 2026-10-27: the worst case of 4 concurrent search/list calls with hostile 10,000-part structures plus the large calendar scenario hit an OOM kill at RSS 270-276 MiB; gate now cgroup `memory.peak` ≤ 290 MiB and `oom_kill` 0; session-lead gate, spec 080 D86; the `--memory=320m` figures for `list_messages` and `search_messages` are at the end of this paragraph). The figures below were measured at the former 256 Mi limit, in this image under those limits (Linux/arm64, `scripts/memory_probe.py`), one account stays at or below 165 MiB with no OOM kill; two accounts queried concurrently with emoji-heavy time-zone data reach 256 MiB (INTERFACES.md, memory table; spec 080 rev. 4.5 D62). A maximal Graph message (2 MiB answer, 1 MiB attachment list) next to the 240 KiB non-ASCII calendar scenario, 10 calls, measured on 2026-10-05: cgroup `memory.peak` 162–180 MiB and process peak RSS 181–182 MiB over three runs, no OOM kill (gate then 230 MiB). The cgroup figure also counts page cache charged to the container and varies between runs and hosts; one earlier run reached 226.8 MiB. `get_message_status` (hostile IMAP scenario, 2 accounts x 2 concurrent calls) next to 2 concurrent `get_events` accounts: cgroup `memory.peak` 191 MiB, no OOM kill (gate then 230 MiB; INTERFACES.md memory table, 2026-10-22). `get_thread` (hostile IMAP `thread` scenario with 10,000-part BODYSTRUCTUREs, 2 accounts x 2 concurrent calls): cgroup `memory.peak` 145-189 MiB alone and 218-240 MiB next to the calendar scenario; the Graph `thread-graph` scenario 145-151 MiB alone and 217-225 MiB with it; no OOM kill (gate then 245 MiB, owner decision 2026-10-23; INTERFACES.md, 2026-10-23). `list_messages` / `list_unread` (hostile IMAP `list` scenario: 64 KiB headers, 10,000-part BODYSTRUCTUREs, 5,000 candidates, 2 accounts x 2 concurrent workers, BODYSTRUCTURE read two messages per FETCH), at `--memory=320m`: cgroup `memory.peak` 167-173 MiB alone and 245-255 MiB next to the calendar scenario, no OOM kill (gate ≤ 290 MiB at `--memory=320m`, spec 080 D86; INTERFACES.md, 2026-10-27); at the former 256 Mi limit the calendar combination reached 256 MiB and was OOM-killed once. `search_messages` (hostile IMAP `search` scenario: 5,001 hits per folder, 8 KiB candidate rows, 64 KiB headers, 10,000-part BODYSTRUCTUREs; 2 accounts x 2 concurrent workers), at `--memory=320m`: cgroup `memory.peak` 156-168 MiB alone and 250-258 MiB next to the calendar scenario; the Graph `search-graph` scenario 101-104 MiB alone and 180-202 MiB with it; no OOM kill (gate ≤ 290 MiB; INTERFACES.md, 2026-10-27). In the hostile `search --long-from` run with the calendar (8 KiB From per hit, 4 concurrent calls on one CPU) the search itself returns at 16.15-16.45 s, at most about 0.45 s past the 16 s soft stop and under the 20 s hard limit; the 16.2-18.4 s batch wall time includes the concurrent `get_events` call finishing later. The image sets `MALLOC_ARENA_MAX=2`.

**Enabling `outlook` (owner).** The order is fixed by the infrastructure runbook "mcp-hub token store and the Outlook account (#171 onboarding)" in `DEPLOYMENT.md` of `doemefu/homelab`: this repository's Graph mail adapter is merged and rolled out by Flux; SOPS gets the token-store variables and the `outlook` registry entry with its client id; playbook 59 creates the database, the role and the Secret keys; `mcp-hub check-registry --expect-sha …` passes; the pod is deleted; `list_accounts` shows `outlook` mail `auth_expired` (no token yet, expected); then the Graph login below; then a `list_unread` and one `get_message` for `outlook`.

**Enabling `gmail` (owner).** Configuration only, no new image: the infrastructure runbook "mcp-hub: Gmail account (#172)" in `DEPLOYMENT.md` of `doemefu/homelab` adds the credentials and the registry entry through SOPS and playbook 59, then `mcp-hub check-registry --expect-sha …` and a pod deletion. `check-registry` validates the configuration only and does not log in; the first `list_unread` for `gmail` is the real login test.

**Graph login (owner).** Once the token-store keys (`db-username`, `db-password`, `token-encryption-key`) are in `mcp-hub-secrets` and a Graph account (`outlook`) is enabled in the registry, the owner signs in once with the device code (spec 080 [§7.3](https://github.com/doemefu/homelab/blob/main/docs/080-mcp-hub.md); a cluster action, so it needs the owner's go):

```bash
kubectl -n apps exec -it deploy/mcp-hub -- mcp-hub login outlook
# off the LAN, as a one-shot over SSH (e.g. through Cloudflare Access):
ssh -t -i <ssh-key> -o IdentitiesOnly=yes -o ProxyCommand="cloudflared access ssh --hostname %h" <user>@<ssh-host> 'sudo k3s kubectl -n apps exec -it deploy/mcp-hub -- mcp-hub login outlook'
```

- `-it` is required: the command refuses to run without a terminal, so the sign-in code never lands in a collected log.
- It prints a Microsoft address and a code. Open the address in a private browser window, enter the code, and before approving check that the app name is yours and that only mail read and "Maintain access" are requested.
- Exit codes: 0 stored; 1 declined, expired, timed out, refused by Microsoft, token endpoint unreachable or not stored (run it again; a "refused" message names the app-registration settings to check); 2 usage or configuration error (no terminal, unknown account, not a Graph account, token store not configured).
- Re-login: the same command whenever the account shows `auth_expired`; it replaces the stored token and clears a recorded `invalid_grant`. `list_accounts` shows the new status at the next status check or the next call.
- Key rotation: key ids are derived from the key bytes, so a rotation needs no change to these manifests; the procedure (old key → `token-encryption-key-previous`, new key → `token-encryption-key`, remove the previous key only after every Graph row is under the current key) is in the infrastructure runbook of `doemefu/homelab`.

**Verification**

```bash
scripts/smoke_image.sh <image>                     # locally, before a release
kubectl -n apps get pods -l app=mcp-hub            # after a deploy
kubectl -n apps logs deployment/mcp-hub --tail=50
```

After a registry change that enables an account (stage b, spec §11.1): the background status check runs about 30 s after the pod start (`HUB_STATUS_CHECK_ENABLED=true` in `k8s/deployment.yaml`), so `list_accounts` shows `ok` for each working capability shortly after that; until then it shows `unknown`. Each cycle writes one `status_check_cycle` line (`result_count`, `outcome`).

After the WP13c rollout (owner, in claude.ai), per mail account: pick a thread that holds an own reply, find it with `list_messages` (`folder: "all"`) and call `get_thread` with its `ref`. Expect the own reply as `outgoing`, no quoted history in the bodies and an unchanged read state in the mailbox. For `outlook` also check the log:

```bash
kubectl -n apps logs -l app=mcp-hub --since=15m | grep provider_call_failed
```

No line means Graph accepts `uniqueBody` on list requests (spec 080 assumption O37). A line is expected behaviour (the list is read again without `uniqueBody`): record its `outcome` and `exception` on story #44.

### Acceptance after the WP13d rollout

Read-only tool calls in claude.ai by the owner, once per account (`icloud`, `gmail`, `outlook`); no cluster mutation. For each account:

1. `search_messages` with one word known to be in recent mail (30 days).
2. The same with a word containing a non-ASCII letter.
3. `sender` only (a full address or full name).
4. `folder: sent` with a known word.
5. A paging call (`limit: 5`), then one `next_cursor` followed with identical arguments.

Expected: hits, no `account_errors`, `incomplete_accounts` plausible (empty for a small mailbox), `duration_ms` under 10 s per call on iCloud and Outlook (Gmail can take longer, hub#64), and no WARNING or ERROR in the logs besides expected `item_degraded` lines. Outlook items of a search with `query` have `id: null`; open one with `get_message(ref)` (the `sender`-only step keeps `id`s).

### Metrics (homelab#178)

`/metrics` on port 8084 serves the spec 080 §9.7 families (INTERFACES.md §3). Check after a rollout (read-only):

```bash
kubectl -n apps port-forward svc/mcp-hub 8084:8084 &
curl -s localhost:8084/metrics | grep -c '^mcp_hub_'          # 122 counter series + 6 per configured capability
curl -s localhost:8084/metrics | grep 'mcp_hub_account_status{.*} 1$'   # one current status per account and capability
```

Share of HTML bodies with unreliable hidden text (#13; Prometheus keeps 14 days, so no longer range):

```promql
sum(increase(mcp_hub_html_bodies_total{job="mcp-hub",result="uncertain"}[14d])) / sum(increase(mcp_hub_html_bodies_total{job="mcp-hub"}[14d]))
```

The ServiceMonitor (Service port `internal`, job `mcp-hub`) and the alerts `McpHubAccountAuthExpired` (an account in `auth_expired` for 30 min: re-login per spec 080 §7.3 or replace the app password) and `McpHubDown` (not scrapeable for 10 min while the Deployment wants a replica) are applied from the `homelab` repository (playbook 41). Silence `McpHubDown` for a planned stop that keeps the replica count at 1; scaling to 0 (kill switch L3) does not fire it.

## Rollback

Revert the Flux image-update commit on `main` (or the offending code commit) through a pull request; Flux applies the previous tag. The hub keeps no state apart from in-memory status, so a rollback needs no data migration. Before rolling back to an image older than WP13a, remove `mail.own_addresses_ref` from the registry (SOPS, playbook 59), because the older hub rejects the field and does not start. Ids of folders other than the inbox and all cursors stop working after the rollback. Rolling back below WP13b removes `get_message_status`; a routine that calls it fails with an unknown tool. Rolling back below WP13c removes `get_thread`. Rolling back below the metrics change removes `/metrics`: remove the ServiceMonitor first (`homelab` repository, playbook 41), otherwise `McpHubDown` fires.

## Troubleshooting

| Symptom | Check |
|---------|-------|
| Every token gets 401 | `token_rejected` lines: the `check` value names the failing rule (`signature` with `jwks_fetch_failed` → auth-service JWKS unreachable; `subject` → `allowed-subjects` empty or missing, see `allowlist_empty` / `allowlist_unavailable`) |
| An account shows `disabled` | `credential_missing` warnings at start-up name the missing or unreadable key; if every credential is unreadable, try `defaultMode: 0440` on the Secret volume |
| Pod restarts with exit code 2 | `startup_failed` line: `reason` names the invalid variable or registry field |
| A Graph account shows `auth_expired` | `token_refresh` lines for that `account`: `no_token` (never signed in), `invalid_grant` / `invalid_grant_recorded` (Microsoft revoked the grant, also after the app's access is removed in the Microsoft account) or `decrypt_failed` (key changed without rotation) → run the Graph login above |
| A Graph account shows `error` | `token_refresh` with `outcome=error` or `persist_failed`: `exception` names the cause (`KeyUnreadable` = key file missing, unreadable or not strict base64, `KeyLength` = the key is not exactly 32 bytes, `SameKey` = current and previous key are identical; `TokenStoreNotConfigured` = a token-store file is missing; `OperationalError` = the connection failed — with psycopg 3.3.6 a missing database `mcp_hub`, wrong credentials and an unreachable server all show as this cause, the driver does not distinguish them; `ClientRejected` = app registration refused; `ConnectError`, `ConnectTimeout`, `TokenEndpointStatus` and similar = Microsoft's token endpoint unreachable, slow or failing; `CallDeadline` / `TokenLock` = the call ran out of time before or while waiting for a refresh) |
| A Graph account shows `error` after a call | `provider_call_failed` / `status_check_failed` with `exception`: `Forbidden` = Graph answered 403 (a permission or licence problem on the Microsoft side; a re-login does not help, check the app registration's delegated permissions and the account), `Throttled` = Graph answered 429 or 503 and calls fail fast until `Retry-After` (at most 5 minutes) has passed, `Redirect`, `ContentEncoding` or `MalformedJson` = an unexpected Graph answer, `NoInboxId` (status check) or `MalformedFolderId` = a well-known folder id could not be read |
| A new Graph setup shows `error` with `OperationalError` or `DatabaseMissing` | The token-store database or role does not exist yet: run playbook 59 of `doemefu/homelab` (it creates `mcp_hub`), then the Graph login |
| `get_message` answers `not_found` for an `outlook` message | The message was deleted, is a draft, or its parent folder is junk, drafts or outbox (a moved message is fine), or the id belongs to another account |
| `get_message` by `ref` answers `upstream_timeout` | The search over all folders did not complete (soft stop, folder cap, failed batch); the message may still exist. Retry or use the `id` from a list result |
| `get_message_status` answers `incomplete_search` or `thread_checked: false` for some refs while the account stays `ok` | A cap, the 16 s soft stop or a failed batch left those refs unchecked; ask again for only those refs. On a Graph account a failed lookup batch logs a `provider_call_failed` WARNING (`exception` = cause class, for example `Throttled`), also when the call still answers; only the first failed batch of each `outcome`/`exception` class is logged per call (at most 20 lines), so 50 failing reads write one line, and after a `Throttled` answer the later batches of that call fail without a request. On an IMAP account see the next row |
| IMAP `get_message_status` writes a `provider_call_failed` WARNING with `outcome=upstream_timeout` and `exception` `ExamineRefused`, `SearchRefused` or `FetchRefused` | The server answered an `EXAMINE`, `UID SEARCH` or `UID FETCH` of that call with `NO`; the affected refs are `incomplete_search` or `thread_checked: false`, the account stays `ok`. One line per cause class and call (at most three), however many commands were refused. A line on every call points to a mailbox the server refuses to open or search (permissions, a mailbox being migrated, a provider-side limit): check the account's mailboxes with the provider; a single line is a transient refusal, ask again for the affected refs. A mailbox deleted since the cached folder map was built gives one `ExamineRefused` line from the location step on the next call; the map is rebuilt then, so the line does not repeat |
| `get_thread` for an `outlook` thread returns `body_omitted: true` on older messages, with one `provider_call_failed` WARNING | Graph refused or could not serve the list with `uniqueBody` (`outcome`/`exception` name the cause), so the list was read again without it and at most 20 bodies were read one by one, newest first; the others stay omitted. Read them with `get_message` by `ref` |
| `search_messages` lists an account in `incomplete_accounts` | `time_limit`: the 16 s soft stop (Gmail searches take seconds each); `result_cap`: too many matches (iCloud, Gmail: narrow `since` or add filters; Outlook: other or more specific `query` words, because `since` and the filters do not change the Outlook request); `search_refused`: a folder could not be searched (check `provider_call_failed`); `changed_during_call`: mail changed while it was read or a candidate FETCH did not return a hit, repeat the call. Never read an empty result as absence. A failed Outlook `$search` request is an account error: `provider_call_failed` with `exception` `SearchRejected` (HTTP 400: Graph refused the query text), `SearchNotFound` (404) or `UnexpectedStatus` (5xx, an outage) |
| `get_thread` answers `upstream_timeout` | The seed lookup did not finish, or a key search found nothing and did not finish (on Graph also a soft stop after the seed lookup, before the list answered); the thread state is unknown. Retry. A search that found members returns them with `truncated: true` instead |
| `/readyz` 503 | The process has not finished start-up; check the log for `startup_failed` |
| An account shows `auth_expired` | `status_check_failed` line with `outcome=auth_expired` for that `account` and `capability`: the provider rejected the credential (for iCloud: create a new app-specific password, update the credential in SOPS, run playbook 59, delete the pod) |
| An account shows `unreachable` or `error` | `status_check_failed` / `provider_call_failed` lines: `unreachable` = connection or timeout (egress, provider outage), `error` with `outcome=too_large` = a provider answer above 5 MiB (narrow `include_calendars`), other `upstream_error` = an unexpected provider answer |
| An event is missing from `get_events` | `calendar_object_skipped` lines: that calendar object could not be parsed and was skipped on its own |
| 421 or 403 without `WWW-Authenticate` | Request `Host` is not `mcp.furchert.ch` or `Origin` is not allowed (`request` line with `check` `host` / `origin`) |
