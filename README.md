# bin-nag

Quiet ntfy pushes for Dorset bin days that repeat every 20 minutes until you tap **Done**.

- 07:00 the day before: one heads-up
- 18:00-23:00 the evening before: a push every 20 min until Done
- 06:00-07:40 collection morning: nags again if Done never came

Dates come from Dorset Council's API (so bank-holiday changes are picked up), with the usual
fortnightly pattern as a fallback. Done taps are posted to the `<topic>-done` ntfy topic.

Secret: `NTFY_TOPIC`. Test from the Actions tab: run workflow with mode `test`.
