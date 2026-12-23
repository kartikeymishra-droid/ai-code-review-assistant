# 5. Accept a finding only with evidence

**Problem.** Models invent files, lines and problems, and the code they read may try to steer them.

**Decision.** Output must match a schema and name a file shown in the same request, real lines that
overlap changed code, and a quote found at those lines. Otherwise it is dropped and counted by reason.
There is no confidence field, because such numbers are not calibrated. If no output is usable, the run
fails instead of reporting "no issues".

**Consequences.** Some true findings are lost, for example when the model misquotes. We accept that:
wrong comments cost trust. The checks prove a finding is grounded, not that it is correct.
