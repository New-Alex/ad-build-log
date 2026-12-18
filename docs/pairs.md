# Compare two revisions

Panel input is limited to 220,000 characters within the HTTP body limit of 256,000 bytes. Use the CLI for larger images.

Run `ad-build-log compare pair.json --html review.html`. Open the self-contained file offline. Review the actual responses and pictures for private information before attaching it to a PR. Paste the input JSON in Investigate to keep the result on a card. Images stay in the local report. Observations cannot sign a card. Exit 0 means matching examples, 1 calls for review and 2 means invalid input.

```json
{"title":"Repeat booking","limit_percent":20,
 "cases":[{"name":"B","input":["cancel A","book B"],"expected":"reserved"}],
 "before":{"revision":"a","environment":"Windows Python 3.14","warmup":1,"dependencies":2,"inputs":[["cancel A","book B"]],"outputs":["busy"],"ms":[10,10,11,10,10]},
 "after":{"revision":"b","environment":"Windows Python 3.14","warmup":1,"dependencies":1,"inputs":[["cancel A","book B"]],"outputs":["reserved"],"ms":[10,10,9,10,10]}}
```

Freeze inputs, reference outputs, environment, warmup and allowed median increase before measuring. Supply at least five measurements per side in milliseconds excluding warmup. Ranges above 20% of a median need review. Record negative examples including the expected error. Values compare as typed JSON, including array order. Use a frozen ordered list of unique IDs to show which order went missing. Fewer dependencies do not offset a broken example. Inputs and timing conditions are user reports.

For a visual pair add browser, viewport (pixel width and height as a two-element array) and png (base64 without prefix) on each side. Inspect both pictures manually. Limit the file to 2 MB. No remote upload.
