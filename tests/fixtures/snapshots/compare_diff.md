# AgentReplay comparison

- A (baseline): `runs/v1`
- B (candidate): `runs/v2`
- Result: **DIFFERENT: A has 3 tool calls, B has 3**
- First divergence: changed_input `fs.read` - input differs: A='a' B='b'

## Differences

| Kind | A# | B# | Call | Detail |
|---|---|---|---|---|
| changed_input | 2 | 2 | fs.read | input differs: A='a' B='b' |
| removed | 3 | - | shell.run | only in A |
| added | - | 3 | ev\|il&lt;b&gt; | pipe \| and &lt;script&gt;x&lt;/script&gt; &amp; more |
