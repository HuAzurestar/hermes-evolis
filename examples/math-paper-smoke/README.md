# Math-paper rehearsal fixture

This directory is synthetic input for a disposable test-repo branch, not a
research paper. `Main.lean` and `main.tex` state the same elementary theorem.

- Proof: use Lean 4.19.0 and run `lake build` in this directory.
- Paper: build `main.tex` with `tectonic --outdir <existing-output-dir> main.tex`.
  Keep all build products off the source branch.
- Review exercise: attach the first PDF, request a wording change, revise
  `main.tex`, then recompile and attach the second PDF. The old reply must not
  approve the second attachment, even if the PR head is unchanged in a rebuild.

A local build only verifies these inputs. Live acceptance requires three distinct
role executions, provider-read attachment evidence, and a human reply on the
current PDF. Never merge the disposable PR as part of this fixture.
