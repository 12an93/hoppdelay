# Overlay Event Ordering Contract

**Status:** Proposal — requires both parties to merge before the Dec 19 competition.  
**Tracks:** DiveFlow PR #6 (`finn/hoppdelay-overlay-module`), HoppDelay PR #2 (`finn/overlay-ordering-seq`)  
**Coordination:** See DiveFlow issue #3 for deployment timeline.

---

## Problem

HoppDelay's `_overlay_write_lock` serializes *writes* inside a single OS process
but cannot preserve DiveFlow's *intended send order* across concurrent HTTP
connections. The lock documentation in PR #2 previously claimed "first-to-acquire
wins" (factually inverted — it is last-write-wins) and conflated write serialization
with delivery ordering. Both errors were corrected at commit `74fc31c`.

The concrete failure scenario:

```
DiveFlow sends:  [SET Alice  seq=1]  [CLEAR  seq=2]
OS accept order: CLEAR accepted first, SET accepted second
HoppDelay state: thread(CLEAR) finishes, thread(SET) acquires lock LAST → SET wins
Result:          overlay permanently stuck on "Alice" ← wrong
```

This race is documented and test-proven in
`tests/test_lock_ordering_independent.py::test_concurrent_delivery_inversion_is_undetected`.

---

## Assumptions

1. DiveFlow connects to HoppDelay over a local LAN (10.42.x.x or similar). Packet
   reordering is negligible but NOT zero when Node.js issues two rapid fire requests.
2. The primary protection needed is against **concurrent connection inversion** —
   two requests in-flight simultaneously where OS thread scheduling reverses application
   order. This is realistic when DiveFlow sends SET and CLEAR in rapid succession.
3. HTTP/1.1 keep-alive on a **single connection** serialises at the application layer
   already (Node.js default agent reuses sockets). The lock is a no-op in that case.
   The guard below is defensive insurance for two-connection bursts.
4. DiveFlow sends one push per logical event; retries of a failed push reuse the
   same `seq` value (they must not call `push()` again from application code — the
   module handles this transparently since `_seq` is only incremented inside `push()`).
5. HoppDelay reboots rarely and independently of DiveFlow. When HoppDelay reboots,
   its `_overlay_last_seq` resets to 0, and DiveFlow's higher seq values are
   automatically accepted (monotonically larger than 0). No special handling needed.
6. DiveFlow module reload / `configure()` is the restart signal; this generates a new
   `session_id` UUID so HoppDelay resets its seq counter.

---

## Wire Contract (additive — backward compatible)

The existing `POST /api/overlay` payload is extended with two **optional** fields:

```json
{
  "diver":        "Alice Lindqvist",
  "dive":         "5231D",
  "dd":           3.0,
  "score":        null,
  "rank":         null,
  "club":         "IK Simhopp",
  "height":       7.5,
  "judge_scores": null,
  "color":        null,
  "seq":          1,
  "session_id":   "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
}
```

| Field | Type | Required | Semantics |
|-------|------|----------|-----------|
| `seq` | integer ≥ 1 | Optional | Monotonically increasing counter per DiveFlow session. When present, HoppDelay drops events where `seq ≤ last_seen_seq`. Absent → no ordering guard (backward compat). |
| `session_id` | UUID string | Optional with `seq` | Identifies the DiveFlow module instance. When this changes, HoppDelay resets `last_seq = 0` so a restarted DiveFlow's `seq=1` is not stale-dropped. |

### HoppDelay server semantics (inside `_overlay_write_lock`)

```
if seq is present:
    if seq <= 0 or not integer: return 400
    if session_id present and session_id != _overlay_session_id:
        _overlay_last_seq = 0          # session restart detected
        _overlay_session_id = session_id
    if seq <= _overlay_last_seq:
        return 204                     # stale event, idempotent success
    _overlay_last_seq = seq
# proceed to apply state
```

**Key properties:**
- Stale drop returns **204** (not 4xx) so DiveFlow's error-swallowing path is not
  triggered and operators don't see spurious warnings.
- Auth is validated *before* the seq guard so a 401 (wrong token) can never be
  confused with a stale drop.
- `seq=0` and negative seq are rejected with **400** (guard misuse).

### DiveFlow module semantics (`hoppdelay-overlay.js`)

```
module state: _seq = 0, _sessionId = randomUUID()

configure({url, token}):
    _seq = 0
    _sessionId = randomUUID()       # new session_id signals restart to HoppDelay

push(payload):
    if !base || !token: return      # unconfigured — seq NOT advanced
    if dd guard fails: warn, return # invalid payload — seq NOT advanced
    _seq += 1
    wirePayload = { ...payload, seq: _seq, session_id: _sessionId }
    POST wirePayload ...
```

**Key properties:**
- `seq` is not advanced when `push()` is a no-op (unconfigured, invalid payload).
- `buildPayload()` does **not** include `seq`/`session_id`; `push()` injects them.
  Callers never manage ordering state manually.
- `configure()` resets both `_seq` and `_sessionId` atomically.

---

## Implementation Status

| Component | Branch | Commit | Tests | Status |
|-----------|--------|--------|-------|--------|
| HoppDelay seq guard | `finn/overlay-ordering-seq` | local | 17 new HTTP integration tests (147/147 total) | ✅ green, **not pushed** |
| DiveFlow seq injection | `finn/overlay-ordering-seq` (DiveFlow) | local | 14 new ordering tests (118/118 total) | ✅ green, **not pushed** |
| Existing HoppDelay tests | — | — | 130 tests | ✅ unaffected |
| Existing DiveFlow tests | — | — | 92 baseline tests | ✅ unaffected |

**No production changes have been made.** All changes are on local feature branches.

---

## Retries and Restarts

| Scenario | Behaviour |
|----------|-----------|
| DiveFlow sends seq=1; HoppDelay offline; retry | Same `push()` call resolves (network error swallowed). Caller must call `push()` again for the next *different* event. seq=1 not re-issued automatically — that is by design to prevent silent duplicate applies. |
| DiveFlow sends seq=1 SET; HoppDelay temporarily offline; DiveFlow sends seq=2 CLEAR; HoppDelay comes back | HoppDelay accepts both seq=1 and seq=2 in order (last_seq was 0). Normal case. |
| HoppDelay reboots mid-competition | `_overlay_last_seq` resets to 0. All subsequent DiveFlow pushes (seq=N, N≥1 from same session) are accepted because N > 0 always. |
| DiveFlow module reloads / `configure()` called | `_seq=0`, new UUID. Next push sends seq=1 with new `session_id`. HoppDelay detects session change → resets last_seq → seq=1 accepted. |
| DiveFlow sends seq=N twice (identical retry) | HoppDelay returns 204 idempotently; state is NOT changed. Safe. |

---

## Coordination Required (ChatGPT)

The referee-advance path in DiveFlow (ChatGPT-owned) calls
`push(buildPayload(dive, rank))` after awarding a score. No change to the
call site is needed — the ordering fields are injected by `push()` transparently.

**However:** the award path currently calls `push()` once per event (SET + CLEAR).
If two rapid-fire calls are made without awaiting the first (fire-and-forget in
the same event loop tick), they may land in the same OS burst. The seq guard
handles that correctly on HoppDelay's side. But if the award path catches errors
and retries by calling `push()` again (re-incrementing seq), a stale-drop may
occur. **Recommendation:** await `push()` per event, do not retry by calling
`push()` again.

---

## What is NOT Solved

1. **True network reordering** (router-level packet swap): extremely unlikely on LAN,
   not defended against. Acceptable risk for Dec 19.
2. **DiveFlow sends same seq twice with *different* payloads** (bug in caller):
   second application of the same seq is idempotent-dropped. Caller must increment
   seq for each new logical event.
3. **Multiple DiveFlow instances running simultaneously**: each would have a different
   `session_id`; the most-recently-configured instance's events would reset the
   server counter. Acceptable because only one DiveFlow instance should push overlay
   at a time.

---

## Test File Index

| File | Side | Tests | What is verified |
|------|------|-------|-----------------|
| `hoppdelay/tests/test_overlay_ordering_http.py` | HoppDelay | 17 | seq guard: forward, stale, duplicate, session reset, auth, malformed seq, full lifecycle, concurrent inversion |
| `diveflow/test/hoppdelay-overlay-ordering.test.js` | DiveFlow | 14 | seq injection, increment, session_id stability, configure() reset, buildPayload() exclusion, end-to-end with simulated guard |
| `hoppdelay/tests/test_lock_ordering_independent.py` | HoppDelay | 3 | Documents that the lock alone does NOT prevent delivery inversion (motivates this contract) |
| `hoppdelay/tests/test_event_ordering.py` | HoppDelay | 7 | Sequential lifecycle (SET→phase2→CLEAR→SET) over real HTTP |
