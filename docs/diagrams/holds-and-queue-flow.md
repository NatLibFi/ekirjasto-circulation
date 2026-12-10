# ODL hold readiness and queue counting

This diagram describes the branch behavior for ODL/ODL2 license pools. Holds are ordered by start date. `position = 0` means ready for checkout; positions `1..N` are waiting queue positions.

```mermaid
flowchart TD
    A[Refresh license data from source] --> B{Each license refreshed successfully?}
    B -->|Yes| C[Apply current availability]
    B -->|No or missing status URL| D[Set that license available copies to 0]
    C --> E[Recompute pool availability and reserved capacity]
    D --> E
    E --> F[Sort active holds by start date]
    F --> G[Capacity = licenses_reserved]
    G --> H{How many holds?}
    H -->|First up to capacity| I[Set position 0: ready]
    H -->|Remaining holds| J[Set positions 1, 2, 3...]
    I --> K{Was hold already ready?}
    K -->|Yes| L[Keep its existing pickup deadline]
    K -->|No: newly promoted| M[Set reservation period deadline, through end of day]
    J --> N{Was hold ready before?}
    N -->|Yes: lost capacity| O[Return to queue; set expiry about 1 year out]
    N -->|No, existing waiting hold| P[Keep its existing expiry]
    N -->|No expiry set| Q[Set expiry about 1 year out]
    L --> R[Checkout / notification eligibility]
    M --> R
    O --> S[Wait for a later capacity increase]
    P --> S
    Q --> S
```

## Queue counting examples

Capacity below means the pool's current `licenses_reserved` after availability is recalculated from license data and active holds. The first holds are selected by start date.

| Holds in start-date order | Reserved capacity | Result |
| --- | ---: | --- |
| A, B, C | 2 | A and B are ready (`0`); C waits at `1`. |
| A, B, C | 1 | A is ready (`0`); B and C wait at `1`, `2`. |
| A, B, C | 0 | All wait at `1`, `2`, `3`. |
| A at `0`, B at `1`; A is released | 1 | A is ignored during recalculation; B is promoted to `0` before A is deleted. |
| A at `0`, B at `1`; provider says no copy is available at checkout | 0 | The failed reserved hold stays in the database and returns to `1`; B moves to `2`. A later refresh can promote A again. |

## Source refresh and notification cases

- **Successful refresh:** refreshed license counts are applied, then the pool and queue are recalculated from the resulting reserved capacity.
- **Partial or failed refresh:** successful responses are applied; failed licenses (including licenses without a status URL) count as zero available copies. The queue is recalculated conservatively, so stale capacity cannot keep a hold ready. The pool's last-checked timestamp is not advanced as a fully verified refresh.
- **Notification pass:** source capacity is checked first. Notifications go only to currently ready holds covered by verified capacity, in queue order. A ready hold consumes a copy even if it cannot be notified in that pass, so a later hold cannot take that reservation.
- **Checkout:** a hold must still be unexpired and at position `0` when the source has no generally available copies. If the source rejects the reserved checkout as unavailable, the hold remains and the queue is recalculated. Unrelated checkout errors do not themselves return a ready hold to the queue.

## Deadline behavior

- A hold that remains ready keeps its existing pickup deadline.
- A hold newly promoted to ready gets the collection's configured reservation period, ending at 23:59:59 on the final day.
- A ready hold that loses capacity gets a one-year queue expiry. A waiting hold with no expiry also gets one year; an existing waiting expiry is preserved.
