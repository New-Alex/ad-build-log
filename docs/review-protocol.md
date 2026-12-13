# Review messages

Call `submit_review` with a card ID, a fingerprint from `get_card` and a message. `review_request` and `fix` come from the executor. A reviewer or arbiter can send `finding` and `verdict`. All three roles can answer an earlier message with `response`.

```json
{
  "type": "object",
  "required": ["task", "fingerprint", "message"],
  "additionalProperties": false,
  "properties": {
    "task": {"type": "string"},
    "fingerprint": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    "message": {
      "type": "object",
      "additionalProperties": false,
      "required": ["criterion", "body"],
      "properties": {
        "kind": {"enum": ["review_request", "finding", "fix", "response", "verdict"]},
        "criterion": {"type": "string"},
        "body": {"type": "string"},
        "verdict": {"enum": ["pass", "fail", "needs_info"]},
        "severity": {"enum": ["low", "medium", "high", "blocking"]},
        "reproduction": {"type": "string"},
        "reply_to": {"type": "integer", "minimum": 1},
        "references": {
          "type": "array", "maxItems": 8,
          "items": {
            "oneOf": [
              {"type": "object", "required": ["test"], "additionalProperties": false,
               "properties": {"test": {"type": "string"}}},
              {"type": "object", "required": ["file", "line"], "additionalProperties": false,
               "properties": {
                 "file": {"type": "string"}, "line": {"type": "integer", "minimum": 1},
                 "side": {"enum": ["old", "new"], "default": "new"}
               }}
            ]
          }
        }
      },
      "allOf": [
        {"if": {"properties": {"kind": {"const": "verdict"}}},
         "then": {"required": ["verdict", "references", "reproduction"],
                  "properties": {"references": {"minItems": 1}}}},
        {"if": {"required": ["kind"], "properties": {"kind": {"const": "finding"}}},
         "then": {"required": ["severity", "references", "reproduction"],
                  "properties": {"references": {"contains": {"required": ["file"]}}}}},
        {"if": {"required": ["kind"], "properties": {"kind": {"enum": ["fix", "response"]}}},
         "then": {"required": ["reply_to"]}}
      ]
    }
  }
}
```

The default kind is `verdict`. A fix must point to a reviewer finding on a previous fingerprint. A response must refer to a message on the same card and criterion. The server records the client, model, role, timestamp and whether the submission matched the current fingerprint. A stale finding or verdict remains in the history.

Before their verdict on the current version, reviewers see the brief, diff and evidence from the panel check. After two finding-and-fix rounds on distinct versions of the same criterion, an unresolved finding waits for the owner. An arbiter can leave an opinion. The owner still needs a check on this version to accept the card.

### Compare two revisions

Run a check on each revision of the same card and use **Save checked revision** in the fourth workspace pane. A comparison shows the saved evidence and costs attributed to logs attached while that fingerprint was current. Earlier logs without a recorded fingerprint do not contribute to a variant. The owner steps column counts the required criterion marks plus the final decision, rather than the number of historical clicks.
