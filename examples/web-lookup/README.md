# web-lookup: look something up on real public websites

Google Chrome (throwaway profile created by `cua_launch_browser`) inside a private nested Hyprland
sandbox, driven only through the Agent CUA MCP bridge. Nothing touches the host desktop.

Task given to the agent:

> Find out what year the Wayland protocol was first released and who started it, from Wikipedia;
> then open the Python docs for pathlib and tell me the signature of `Path.glob`.

The sites are real and uncontrolled (Wikipedia, docs.python.org): fundraising banner, autocomplete
popup, a long page with a sidebar table of contents. Rules the script follows: start at each site's home
page, use the site's own search box and links, never build a deep URL by hand.

## Steps (all through the bridge)

| # | Tool | Goal / call |
|---|------|-------------|
| 1 | `cua_sandbox_create` | 1280x720 sandbox, agent cursor on |
| 2 | `cua_launch_browser` | `https://en.wikipedia.org/` |
| 3 | `cua_act` (only if the banner is up) | `Click the "Close" button of the donation banner` |
| 4 | `cua_act` | `Type "Wayland protocol" into "Search Wikipedia"` with `text_inputs {"search wikipedia": "Wayland protocol"}` |
| 5 | `cua_act` | `Click the "Wayland (protocol)" suggestion link` (autocomplete popup) |
| 6 | `get_browser_state`, `get_window_state` + `scroll` | read the infobox rows ("Original author", "Release") from the rendered article, then scroll down to the Overview section |
| 7 | `browser_navigate` | `https://docs.python.org/3/` (home page, same tab) |
| 8 | `cua_act` | `Type "pathlib" into "Quick search" and click "Go"` with `text_inputs {"quick search": "pathlib"}` |
| 9 | `cua_act` | `Click the "pathlib — Object-oriented filesystem paths" search result link` |
| 10 | `cua_act` | `Click the "Reading directories" link in the sidebar` (page jumps to `Path.glob`) |
| 11 | `get_browser_state` | read the `Path.glob(...)` heading from the page |
| 12 | `cua_sandbox_destroy` | unless `--keep` |

Notes on how the goals are worded: `cua_act` only types text that is passed in `text_inputs` whose key
matches the field label (a quoted string in the goal alone is not typed), and the suggestion link has to be
called a "link" or it is not distinguished from the search box.

## Ground truth

The facts are read from the rendered pages through the tool. The script then fetches the two pages once each
with plain `urllib` (verification only, never used to drive the browser) and requires:

* the infobox "Original author" read from Wikipedia appears in the page, is "Kristian Høgsberg", and the infobox
  "Release" row carries the year read (expected: 2008, "30 September 2008");
* the `Path.glob(...)` signature read from the page equals the `<dt id="pathlib.Path.glob">` signature in
  the independent HTML (at the time of writing: `Path.glob(pattern, *, case_sensitive=None, recurse_symlinks=False)`).

Exit code 0 only if all checks pass. A JSON summary with per-step `cua_act` status and timings is printed.

## Run

```
python3 examples/web-lookup/run.py                       # run, clean up
python3 examples/web-lookup/run.py --keep                # leave the sandbox up
python3 examples/web-lookup/run.py --record clip.mp4     # record the sandbox output (grim -> ffmpeg)
```

Requirements: the Agent CUA bridge and cua-driver running, network access, Google Chrome or Chromium,
and `grim` + `ffmpeg` for `--record`. Recording grabs frames from the nested headless output only.

## Expected output

```
[  ..s] cua_act type in Wikipedia search: completed in 2 steps
[  ..s] read from the Wikipedia page: started by 'Kristian Høgsberg', year '2008'
[  ..s] read from the docs page: signature 'Path.glob(pattern, *, case_sensitive=None, recurse_symlinks=False)'
  [PASS] ... (six checks)
RESULT: PASS
```

Timings depend heavily on machine load: the long pathlib page makes `get_browser_state` slow, and a
`cua_act` click that triggers an anchor jump spends most of its time in the post-action settle wait.
