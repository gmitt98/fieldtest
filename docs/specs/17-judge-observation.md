# Spec 17 — What the judge did

**Tier** 1 · **Depends on** 01, 02, 08 · **Status** shipped in 0.4.0

## §1 Problem

Spec 01 records the judge that was asked for. The provider decides which judge
answers. It can refuse a setting, serve another model under the same name, or
cut the verdict off, and until 0.3.2 a run recorded none of these.

A hosted judge cannot be guaranteed to hold still. The promise fieldtest can
keep is narrower: it never sees the judge change without saying so.

## §2 Requirements

1. An adapter reports the model name in the provider's reply. An absent name is
   unknown, never a match.
2. Two runs that recorded different names for the same request are not compared
   automatically. The reason names both.
3. Upgrading costs no one a baseline. A run with no recorded name stays
   comparable, until a newer run shows the model was swapped. After that an
   older run has to name its model to be used.
4. `defaults.judge_require_pinned` stops a run on the first refused parameter,
   writes no results, exits 1, and cancels judge calls not yet started.
5. `defaults.judge_max_tokens` sets the output cap. A verdict lost to the cap is
   an error that names the setting.
6. An eval whose type differs from the baseline is compared to nothing and is
   named wherever the delta is shown.
7. What a provider did belongs to one run. Runs in the same process do not share
   a record.

## §3 Decisions

**The answering model is not in the fingerprint.** Requirement 3 rules it out:
every earlier run would hash differently from every later one. `same_judge()`
compares the names beside the fingerprint, when both runs have them. The cost is
that a CI check reading only `judge.fingerprint` does not see a swap, and the
README says so.

**The eval type is read from rows, not the summary.** Every result file has it
there. The first attempt read the summary, which has no type, and marked every
eval of every older baseline as changed.

**`calibrate` ignores `judge_require_pinned`.** The gate protects rates someone
will act on. A panel is how you find out whether an unpinnable judge is good
enough to switch to.

## §4 What this does not cover

A model that changes behind an unchanged reported name. No single run can show
that. Rescoring a fixed output set on a schedule can.
