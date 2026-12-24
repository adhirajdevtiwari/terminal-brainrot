# terminal-brainrot

A video playing as coloured ASCII art in the corner of your terminal, on a loop, while you use the rest of it.

![the player running in a corner pane](demo.gif)

The same thing as a 14 second mp4: [demo.mp4](demo.mp4).

One Python file, no pip installs. It calls `ffmpeg` to decode, and `yt-dlp` if you hand it a URL.

## What it actually is

Your terminal is a grid of cells. Each cell can hold one character, one foreground colour and one background colour. This splits every cell into sub-pixels, samples the video down to that grid, and paints each cell with a block character so the sub-pixels show through. A cell drawn with `▀` carries two pixels, one above the other. A cell drawn with `▄` carries two, one below the other. Do that across the window and a video appears.

The pane part is separate. `--pane 28x30` makes the player draw inside a fixed box, addressing every row with an absolute cursor move and never writing a newline, so it cannot scroll or clear the rest of your screen. The frames go in the box and nothing else is touched.

It is not useful. That is the whole reason to build it.

## Install

You need Python 3.8 or newer and `ffmpeg` on your PATH.

```
winget install --id Gyan.FFmpeg -e        # Windows
brew install ffmpeg                        # macOS
sudo apt install ffmpeg                    # Debian / Ubuntu
```

Close and reopen your terminal, then check with `ffmpeg -version`.

`yt-dlp` is only needed if you pass a URL instead of a file:

```
winget install --id yt-dlp.yt-dlp -e       # Windows
brew install yt-dlp                        # macOS
python -m pip install -U yt-dlp            # anywhere
```

## Run

```
python brainrot.py clip.mp4 --loop --pane 28x30 --corner br --border
```

Or straight from a link, downloaded once and then looped from disk:

```
python brainrot.py "https://www.youtube.com/shorts/XXXXXXXXXXX" --loop --pane 28x30 --border
```

Full screen instead of a pane:

```
python brainrot.py clip.mp4
```

Or point it at a channel and let it run:

```
python brainrot.py --feed "https://www.youtube.com/@channel/shorts" --pane 28x30 --border
```

| flag | what it does |
| --- | --- |
| `--loop` | play forever. `ffmpeg -stream_loop -1` wraps round inside the decoder, so there is no restart gap and no drift |
| `--pane WxH` | draw inside a fixed box of W by H cells instead of the whole terminal |
| `--corner tl\|tr\|bl\|br` | which corner the pane sits in (default `br`) |
| `--border` | draw a box around the pane |
| `--label TEXT` | text on the bottom border line |
| `--mode half\|quad\|braille` | renderer, see below (default `quad`) |
| `--fps N` | cap the frame rate. Halves the CPU cost at 30 |
| `--ramp [CHARS]` | classic ASCII instead of blocks: one character per cell, picked by brightness |
| `--feed URL` | play a list of clips one after another, forever. See below |
| `--shuffle` | with `--feed`, play the list in random order |
| `--cache-mb N` | with `--feed`, cap the clip cache (default 500, 0 for no cap) |

Press `q` or Ctrl+C to quit. The cursor, colours and line wrapping are restored on the way out.

## Endless feed

One clip on loop is not the point. Point it at a channel's Shorts tab and it plays one after another, forever.

```
python brainrot.py --feed "https://www.youtube.com/@channel/shorts" --pane 28x30 --border
```

![one clip after another in the same pane](feed.gif)

`--feed` takes a channel's Shorts tab, a playlist, a single video, or a file with one URL per line. yt-dlp resolves the list in flat-playlist mode: one request, no per-video metadata, and nothing downloaded until a clip is due.

How the switch stays invisible: the next clip is downloaded and decoded while the current one plays, and its first frame is already in memory when the switch comes. Measured on this machine, the time between the last frame of one clip and the first frame of the next is 0 to 9 ms, less than one frame at 30 fps. A 14 second recording of three different clips back to back is in [feed-demo.mp4](feed-demo.mp4).

The honest part: it fetches ahead by exactly one clip, not ten. YouTube rate-limits and bot-checks clients that pull hard, and a player that grabs a whole channel at once is how an address gets blocked. Every clip is cached on disk by URL, so a clip that comes round again is not fetched twice, and the cache is trimmed oldest-first once it passes `--cache-mb`.

A clip that fails to fetch or decode is skipped and the feed carries on.

## Three renderers

Every mode splits a cell into sub-pixels, thresholds them against their own mean, and paints the "on" sub-pixels with the foreground colour and the rest with the background. A cell only gets two colours, so that is the approximation all three share.

| mode | sub-pixels per cell | colour | what it gives you |
| --- | --- | --- | --- |
| `half` | 1 x 2 | two per cell | the original look. Square pixels, coarse |
| `quad` | 2 x 2 | two per cell | twice the horizontal detail, colour kept. The default |
| `braille` | 2 x 4 | one per cell | twice the detail in both directions, colour flattened |

![the same frame in all three modes](modes-compare.png)

Same frame, same 28x30 pane, all three modes. The overhead sign goes from a smear in `half` to readable letters in `quad`. `braille` has the sharpest shapes of the three but the dot grid is visible everywhere and the colour goes flat, because a cell only gets one colour for its dots. On video, `quad` is the right default. `braille` earns its place on line art, a dark scene, or anything where shape matters more than colour.

## What it costs

Measured by running the player on a real 480x1040 gameplay clip, 240 frames each, in a 28x30 pane at the source's 60 fps:

| mode | pane | render per frame | frames dropped | average fps | share of one core |
| --- | --- | --- | --- | --- | --- |
| half | 28x30 | 1.8 ms | 2 of 240 | 59.7 | 7% |
| quad | 28x30 | 3.2 ms | 1 of 240 | 59.9 | 16% |
| braille | 28x30 | 4.6 ms | 1 of 240 | 59.8 | 25% |
| quad | 55x60 | 9.7 ms | 3 of 240 | 59.3 | - |

`quad` costs about 2.3x `half` in CPU and `braille` about 3.6x. None of them drop frames at 60 fps, and the renderer is a small part of the budget next to `ffmpeg`'s decode. Numbers from a single-vCPU cloud VM (AMD EPYC 9655, Python 3.10); a laptop core will be quicker.

## Pane size beats renderer

The honest finding from building this: resolution is cells times sub-pixels, and cells are the part you can actually change. Going from `half` to `quad` at 28x30 is a modest improvement. Going from a 28x30 pane to a 55x60 pane is the jump that makes the game readable.

![28x30 next to 55x60](size-compare.png)

If you want to watch rather than glance, size the pane up before you reach for a fancier renderer.

## Putting it in a pane

The player cannot draw over another program's terminal. There is no compositor; two processes writing to one terminal fight over the same cells. What `--pane` does is stay inside its rectangle and never touch the rest, which holds until whatever owns the screen redraws that area. Your shell prompt will eat it.

So give it its own pane or window.

Windows Terminal, splitting the current tab, player on the right:

```
wt -w 0 split-pane -V -s 0.3 cmd /k python brainrot.py "https://www.youtube.com/shorts/XXXXXXXXXXX" --loop --fps 30
```

tmux, on macOS, Linux or WSL:

```
tmux split-window -h -l 32% "python3 brainrot.py 'https://www.youtube.com/shorts/XXXXXXXXXXX' --loop --fps 30"
```

Inside its own pane the player fills that pane, so `--pane` is not needed. Use `--pane` when you want a corner of a terminal you are already using, over content that is not being redrawn.

## Limits

- **No true overlay.** A process cannot paint over another program's terminal without a compositor. A separate pane or window is the real answer.
- **Resolution is cells times sub-pixels.** A 28x30 pane is 56x60 pixels of picture in `quad` mode. You can tell it is a game; you cannot read the score.
- **Quadrant glyphs need a font that has them.** Windows Terminal with Cascadia, most modern terminal fonts, and any Linux terminal: fine. Old `conhost` with Consolas: you will see boxes. `--mode half` is the fallback.
- **Braille is the most font-dependent.** Terminals draw braille dots as small circles with gaps, so how dotty it looks depends on your font and size.
- **The loop seam is the clip's seam.** `--loop` repeats the file exactly. If the first and last frames do not match, you will see a jump once per loop.
- **A URL is downloaded once** into a cache folder in your temp directory, then looped from disk. YouTube sometimes wants a sign-in; `yt-dlp --cookies-from-browser` handles that.
- **Feed mode is not a scraper.** It fetches one clip ahead and keeps what it downloads. Pointing it at a large channel for a long time is a steady download per clip, the same traffic as watching them, not a bulk pull.

People have been rendering video into terminals for a long time. This one adds a corner pane, a loop that does not stutter, and a quadrant renderer that keeps colour at twice the detail.

## Licence

MIT. See [LICENSE](LICENSE).

`ffmpeg` and `yt-dlp` are called as external programs, not bundled. They keep their own licences.

The demo clip is Subway Surfers gameplay from the Internet Archive.
