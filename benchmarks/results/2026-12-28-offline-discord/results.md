# Profile follow-ups, December 28

The [offline simulator dump](simulation.json) adds three synthetic turns to
mock Discord v11. A member asks about shortening a title, another member
suggests a different name, and the original caller agrees to the shorter
title after 16 simulated minutes. One profile write kept the existing handle.
The test checked the stored title and unrelated preference through a new
prompt two simulated days later. Diagnostics dispatch is tested separately.

All 38 scripted turns and 16 alert, prediction and memory checks passed.
All 50 archived replays matched the previous tool results and expected
grades (35/38 and 12/12). This tests execution and persistence, not live model
judgment. No production data or paid API calls.
