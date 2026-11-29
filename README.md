# Tektronix AFG31252 adapter for ArbDraw

This package registers `tek-afg31252` with the [ArbDraw Python bridge](https://github.com/baldengineer/arbdraw).
Install it in the same Python environment as the bridge. From an ArbDraw
checkout containing the AFG31252 profiles and packed upload support, run the
following commands on Windows and open the local URL printed by the bridge.
Restart an existing bridge after installation so it discovers the entry point.

```powershell
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m pip install "git+https://github.com/baldengineer/tek-afg31252-arbdraw-adapter.git"
.\.venv\Scripts\python.exe -m python_bridge --serve-app .
```

1. Connect the AFG over Ethernet or its USB device port. On the AFG, select
   Basic mode and Continuous on the destination channel. Set that channel's
   load to match the actual termination. The adapter reads the load from the AFG.
2. In ArbDraw select the source channel and the **Tektronix AFG31252 (Basic mode)**
   profile. The profile defaults to 1,000 points. The shared project clock
   determines the record duration.
3. In **File → Send to AWG**, connect, enter the AFG's LAN address
   (or `TCPIP0::<hostname>::inst0::INSTR`) or select the USB resource, click **Identify**,
   and choose hardware channel 1 or 2. Send replaces the corresponding volatile
   edit memory. Select **Enable output** only when you want the output active.

   After identification, both upload modes check the AFG error queue. They
   accept the initial `-500,"Power on"` event after a reboot and check the next
   entry before continuing. Other errors and power events during upload stop
   the transfer.
4. The result gives the verified memory, point count, repetition frequency and
   output state. To prepare two outputs, upload both records with the outputs
   off, then enable the desired channels on the AFG. Firmware 1.6.5 reports
   `EMEM` for either selected bank. When the other output is on and reports
   `EMEM`, the adapter asks you to turn it off before overwriting a bank.

## Full memory in Advanced mode

Use AFG31252 firmware 1.6.5 or later. Turn both outputs off and disable voltage
coupling. Stop any sequence prepared outside ArbDraw.
Select **Tektronix AFG31252 (Advanced mode)** on the source channel and open
**File → Send to AWG**. Connect and select the destination as above.

* For a drawing, choose **Original points**, **16 Mpoints (standard)**, or
  **128 Mpoints (expanded)** under **Editor upload depth**. Expansion linearly
  interpolates the entire periodic record, including its wrap to the first point.
  Record duration and repetition frequency stay the same. At 2 GSa/s, the
  shortest full-depth records are 8.388608 ms and 67.108864 ms respectively.
* For independent samples at every point, choose a headerless, single-channel
  signed 16-bit little-endian file (`.s16le`, `.pcm`, or `.bin`). Enter its
  sample rate in Sa/s and the voltages represented by −32768 and +32767.
  The adapter maps the samples to the instrument's 14-bit DAC. A file with
  16,777,216 samples is exactly 32 MiB. A file with 134,217,728 samples is
  256 MiB. This path streams from disk and bypasses the editor's 1,000,000-point
  limit. **Use editor waveform** clears the file selection.

The Advanced clock ranges from 1 µSa/s to 2 GSa/s. A record requires at
least 168 points. The expansion requires the corresponding instrument memory.
Both channels share a sample clock and a single Continuous table entry. If the
other channel already has a waveform, match its length and clock or remove its
assignment on the front panel. To prepare a pair, send the first with output
disabled, then send the second. Send starts the engine with both physical
outputs gated off, sets the calibrated analog levels, then enables the selected
output only if requested. With output disabled, press the channel's output
button to play the prepared signal. If you stop and restart the sequencer
manually, send the record again to reapply the analog levels.

The bridge streams native TFWX to internal storage in 512 KiB SCPI blocks,
imports the file into the waveform list, assigns the channel, and verifies the
point count, clock, analog amplitude, offset and output state. Firmware 1.6.5
can change analog gain when starting the sequencer, so the adapter applies the
source voltage controls after startup. Allow several minutes for expanded memory.
Completed files are reused by content and kept under `M:/AD1_…` or `M:/AD2_…`
for replay. Remove unneeded records using the instrument file browser.
See the [Tektronix firmware 1.6.5 release notes](https://www.tek.com/en/support/software/firmware/afg31000-series-firmware-v165).

## Basic-mode transfer

The adapter takes the bridge's selected-channel version 1 document. It uses
`waveform.values` in volts and `AWG.frequencyHz` in whole records per second.
It maps the voltage interval to unsigned DAC codes 0–16382 and writes one
big-endian 16-bit IEEE 488.2 definite-length block using
`TRAC:DATA EMEM1,` or `TRAC:DATA EMEM2,`. Binary readback normally verifies
every word. On firmware 1.6.5, VXI-11 full-memory reads can time out after
the AFG accepts a large record. For LAN uploads above 16,000 points on that
firmware, the adapter checks operation completion and the error queue, then
verifies the selected memory and channel settings. The result states that the
AFG acknowledged the upload and individual samples were not read back.
The adapter sets amplitude, offset, normal polarity and repetition rate
on the destination and checks the settings before enabling output. Channel
frequency and voltage coupling must be off. Each output should have its own
edit memory. Front-panel files and user waveform slots are unnecessary.

Basic mode accepts 2–131,072 points per record and 1 mHz–125 MHz repetition.
The DAC runs at 2 GSa/s through 16,384 points and 250 MSa/s above that length.
The adapter requires enough DAC intervals to play every uploaded point once
per record. At 50 Ω, the voltage range is ±2.5 V and the maximum span is
5 Vpp. At high impedance those limits are ±5 V and 10 Vpp. The 16 Mpoint
Advanced-mode sequencer uses a different programming interface.

See the [Tektronix specifications](https://www.tek.com/en/datasheet/arbitrary-function-generators),
[programmer's manual](https://www.tek.com/en/-/media/documents/077148803_afg31000_series_programmersmanual_nov2020.pdf)
and [Tektronix binary upload example](https://my.tek.com/en/tektalk/signal-gen/205c8abe-dc53-ed11-a81b-000d3a324ccc).

## Tests

From this adapter checkout, run `python -m pip install -e .` and
`python -m unittest discover -s tests`. Tests use simulated VISA sessions.
Installing the ArbDraw bridge in the same environment also enables the HTTP
entry-point integration test.

### LAN bench verification

An AFG31252 running firmware 1.6.5 received two 128-point records through the
bridge over VXI-11. Both banks passed DAC-word readback. An MSO58B captured
25,000 samples per trace with 1 MΩ inputs and the AFG set to High Z. The
frequencies below use rising crossings of each trace's midpoint. Peak-to-peak voltage is the
difference between the largest and smallest captured samples.

| AFG output | Scope input | Requested waveform | Measured frequency | Measured Vpp |
| --- | --- | --- | ---: | ---: |
| CH1 | CH5 | 1 MHz sine, 1 Vpp | 0.99984 MHz | 1.008 V |
| CH2 | CH6 | 2 MHz triangle, 1 Vpp | 2.00018 MHz | 1.008 V |

Each output was enabled only for its own capture. Both outputs read back off
afterward.

A 131,072-point Basic record also played over LAN on firmware 1.6.5. With
CH1 set for 0.5 Vpp into 50 Ω and MSO58B CH5 terminated in 1 MΩ, a four-level
record repeated at 1.000 kHz. CH5 measured −0.510, −0.260, +0.125 and +0.499 V.
Both outputs read back off after the capture.

On the Windows bench, the AFG enumerated as a USBTMC device, but NI-VISA
timed out writing `*IDN?` even when USB was connected before power-up.
Successful USB waveform transfer remains unverified.

In Advanced mode, the same AFG (`AFG3DEMO`) played the following independent
sample files at 2 GSa/s. The MSO captured 1,250,000 samples on CH5 for each
measurement. Repetition was measured between wraparound edges, and each level
was measured at the center of its quarter of the record.

| Uploaded points | Expected repetition | Measured repetition | Four measured levels (V) |
| ---: | ---: | ---: | --- |
| 16,777,216 | 119.20929 Hz | 119.20929 Hz | −0.504, −0.256, −0.008, +0.496 |
| 134,217,728 | 14.90116 Hz | 14.90118 Hz | −0.512, −0.256, −0.008, +0.496 |

The local ArbDraw UI in Edge also sent a 1,000-point, 100 Hz editor triangle
using the 16 Mpoint depth selector. The AFG reported 1.6777216 GSa/s. CH5
measured 99.95 Hz and −0.520 V to +0.704 V for requested levels of −0.5 V
and +0.7 V.
