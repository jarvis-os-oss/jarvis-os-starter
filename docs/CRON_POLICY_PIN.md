# cron-policy-pin (opt-in plugin)

A cron job without its own model runs on the main model of the agent. A simple
reminder then costs as much as a code review, and every change of the main model
silently changes all jobs. This plugin gives each new cron job a model, provider
and reasoning effort from one policy file.

Ships as a plugin directory (`plugins/cron-policy-pin/`). It is off by default,
twice: Hermes loads it only when the operator lists it in `plugins.enabled`, and
as long as `policy.json` contains a `REPLACE_WITH_*` placeholder it neither pins
nor blocks anything and only logs a hint. No upstream patch, stdlib only.

## Flow

1. The agent creates a job through the `cronjob_manage` tool. That tool does not
   accept `model`, `provider` or `reasoning_effort`.
2. The hook `post_tool_call` reads the new job from the store, assigns a class
   and fills the missing fields. Values that are already set stay. Model and
   provider are only filled together, never one next to a foreign other.
3. Script jobs (`no_agent`) are skipped.

## Classes

| Class | Meant for | Assigned when |
| --- | --- | --- |
| C | code, legal, finance, infrastructure | a C keyword in the name or prompt |
| B | text work, monitors, anything unclear | a monitor gate, a risk word, a B keyword, or nothing matches |
| A | simple reminders | an A keyword in the name, none of the above, prompt up to 800 characters |

The first matching row wins. Jobs with a word from `monitor_name_words` in their
name go to C only for a C keyword in the name. Keywords match at the start of a
word, so `code` hits "codebase" but not "hardcoded". The shipped lists are
English examples. Add the words of your own job names.

## Configure

Edit `plugins/cron-policy-pin/policy.json`:

1. Replace all `REPLACE_WITH_*` placeholders with your provider and model IDs.
2. Adjust the keyword lists.
3. Optional: `allowed_model_patterns` and `denied_model_patterns` (regex on the
   lower-cased model ID). Both ship empty, so no model is blocked. They apply to
   a model named in a `cronjob_manage` call. A stored job outside the rules is
   logged as `violation` and not changed.

| Variable | Meaning |
| --- | --- |
| `CRON_POLICY_PIN_DISABLE=1` | Kill switch, both hooks do nothing |
| `CRON_POLICY_PIN_CONFIG` | Alternative policy file (keeps your values out of upstream merges) |
| `CRON_POLICY_PIN_LOG` | JSONL log (default `$HERMES_HOME/logs/cron_policy_pin.log`, contains job names, never prompts) |

## Enable

1. Copy `plugins/cron-policy-pin/` to `$HERMES_HOME/plugins/` of each profile
   that creates cron jobs.
2. Add `cron-policy-pin` to `plugins.enabled` in the `config.yaml` of that profile.
3. Restart the gateway of that profile.
4. Let the agent create a paused test job, check the fields and the log line
   `pinned`, then remove the job.

To switch it off, remove the entry and restart. Jobs that are already pinned keep
their model.

## Limits

- Jobs created through the `hermes cron` CLI or a dashboard are not covered,
  because no tool call takes place. Existing jobs are not changed either.
- The classes are a keyword heuristic. When in doubt a job lands in B.
- A broken policy file or a store error leaves the job as created and writes a
  warning (fail-open).

## Tests

```
python3 -m unittest tests.test_cron_policy_pin -v
```
