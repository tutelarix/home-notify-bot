# Camera collage performance research

## Candidate recorded on 2026-11-24

Use one short FFmpeg seek per frame and run the three extractions concurrently.
The benchmark used one decoder thread per process, up to four FFmpeg processes
across the bot, and up to two active collage jobs. Preserve the 1080p archive,
the current JPEG output, and the verified frame times at T − 1 s, T + 1 s and
T + 6 s from the first event's `dateTime`. See the
[Hikvision usage guide](usage.md#hikvision-recorder-alerts).
Retain the existing extraction path if the fast path cannot verify all three
frames.

| Windows test after download | One short seek per collage | Parallel short seeks |
| --- | ---: | ---: |
| One collage, median across three recordings | 6.77 s | 2.28 s |
| Three events, median time until all collages were ready | 12.00 s | 4.45 s |
| Third event, median wait for a collage slot | 4.60 s | 2.24 s |

The Windows runs used H.265 recordings on a Windows PC. Two jobs
arrived together and the third followed after 0.25 seconds in the burst test.
The table combines the solo and burst comparisons from separate runs. In a
later three-round check, the parallel configuration finished the burst in a
median 4.39 s. Different FFmpeg filter, JPEG and decoder thread settings did not
show a consistent improvement. On macOS the parallel extractions matched the
reference frames in all 54 recordings with verified timestamps in the 55-episode
sample.

These timings cover local extraction and collage composition. Recorder archive
availability, download, timestamp scanning, and Telegram delivery are measured
separately. The Windows test did not reach the one-second target.

## Other software paths checked on 2026-11-24

- **Group the first two frames in one FFmpeg process.** On three macOS test
  recordings, the median was 0.262 s, compared with 0.199 s for the parallel
  candidate. The JPEGs matched byte for byte. Fusing three inputs and collage
  composition in one process took 0.228 s and encoded the final JPEG once, so
  the JPEG bytes differed. A loopback decoder preserved the JPEG bytes and
  took 0.345 s. See the [FFmpeg filtering and loopback documentation](https://ffmpeg.org/ffmpeg.html#Detailed-description).
- **Call the FFmpeg libraries in process using PyAV 19.0.2.** The prototype
  reused the three short seeks. With the source color space and range passed
  through resizing, every selected timestamp and resized frame matched the
  FFmpeg reference in the 54 verified macOS recordings. The median time for
  local extraction and collage composition fell from 0.262 s to 0.173 s,
  measured with alternating run order. All 54 final collages had identical
  pixels and JPEG payloads. The CLI output also included a JFIF header. One
  other recording had an unverified frame and was skipped by both paths. See the
  [PyAV container API](https://pyav.basswood.io/docs/stable/api/container.html).
- **Use a different HEVC decoder, libde265 1.1.3.** On this Apple Silicon Mac,
  three single-threaded comparisons decoded 120 frames per recording with
  each decoder. Across three runs per recording, libde265 took about three
  times as long as FFmpeg's libavcodec. The frame counts and sampled luma
  values matched. The test used identical compressed video packets and timed
  only decoding. See the [libde265 1.1.3 release](https://github.com/strukturag/libde265/releases/tag/v1.1.3).

## PyAV follow-up on Windows

PyAV 19.0.2 and the parallel FFmpeg candidate processed the same three test
recordings at 1080p. Each job used three short seeks. The test allowed two
active collage jobs and started the third event 0.25 seconds after the first
two. Each burst method ran three times in alternating order.

| Metric, median | Parallel FFmpeg | Parallel PyAV |
| --- | ---: | ---: |
| One collage | 2.428 s | 2.428 s |
| All three collages ready | 4.689 s | 4.298 s |
| Third event waiting for a collage slot | 2.137 s | 1.893 s |

Both methods generated all nine collages in the burst comparison. PyAV was
faster in two of three rounds. A separate pixel comparison of the completed
JPEGs found differences in all three Windows recordings. The cause of the
Windows pixel differences is unverified. The parallel FFmpeg candidate remains
the recommended first implementation for this setup.

## Implementation replay

The macOS offline replay used the public archive interface with an HTTP stub
serving 55 locally saved camera episodes. The old and new implementations each
produced 54 byte-identical collages with matching frame times. Both kept the
remaining alert text-only because a frame time could not be confirmed. All 54
collages used the short seeks without needing the full decode. The median time
spent in FFmpeg was 1.01 s before implementation and 0.22 s afterward. The
Windows figures above are prototype measurements.
