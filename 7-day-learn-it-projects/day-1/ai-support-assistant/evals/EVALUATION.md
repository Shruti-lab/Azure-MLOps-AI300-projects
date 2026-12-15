# Deepeval - Confident AI dashboard after running tests:
https://cloud.confident-ai.com/share/test-runs/cmxehelfw001hd107u8wzp3k5



# To test using deepeval

## Viewing Test Results: CLI and Browser/UI Options

Yes! You have both options — CLI output and a browser-based UI.

### 1. CLI Output (default)

When you run:

```bash
deepeval test run test_chatbot.py
```

Results are printed directly in the terminal, showing pass rate, passed/failed counts, and evaluation cost.

### 2. Browser UI via Confident AI

After the test run completes, results are cached locally and you can upload/view them on **Confident AI** — a web-based platform for analyzing test results:

```bash
deepeval view
```

This opens the latest test run in your browser on Confident AI. [[Save Results](https://deepeval.com/docs/getting-started#save-results)]

To connect to Confident AI, log in first:

```bash
deepeval login
```

### 3. Mark a Run as Official Baseline

When running tests, you can use the `--official` flag to mark it as the official baseline on Confident AI:

```bash
deepeval test run test_chatbot.py --official
```

[[test command](https://deepeval.com/docs/command-line-interface#test)]

### 4. Terminal TUI (middle ground)

If you don't want a browser but want more than plain CLI output, `deepeval inspect` opens an interactive **terminal UI** (TUI) to explore traces, metric scores, inputs/outputs, and tool calls: [[inspect command](https://deepeval.com/docs/command-line-interface#inspect)]

```bash
pip install 'deepeval[inspect]'
deepeval inspect
```

![](https://deepeval.com/media/screenshots/deepeval/inspect-trace-tree.webp)

### Summary

| Option | Command | Where |
|---|---|---|
| Plain output | `deepeval test run` | Terminal |
| Interactive TUI | `deepeval inspect` | Terminal |
| Full web UI | `deepeval view` | Browser (Confident AI) |