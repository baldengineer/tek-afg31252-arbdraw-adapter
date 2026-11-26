# Tektronix AFG31252 adapter for ArbDraw

This package registers `tek-afg31252` with the ArbDraw Python bridge. Install
it in the same Python environment as the bridge. From the ArbDraw checkout on
Windows, run the following commands and open the local URL printed by the bridge.
Restart an existing bridge after installation so it discovers the entry point.

```powershell
.\.venv\Scripts\python.exe -m pip install -e .\adapters\tek-afg31252
.\.venv\Scripts\python.exe -m python_bridge --serve-app .
```

1. Connect the AFG's USB device port to the computer. On the AFG, select
   Basic mode and Continuous on the destination channel. Set that channel's
   load to match the actual termination. The adapter reads the load from the AFG.
2. In ArbDraw select the source channel and the **Tektronix AFG31252 (Basic mode)**
   profile. The profile defaults to 1,000 points. The shared project clock
   determines the record duration.
3. In **File → Send to AWG**, connect, select the USB resource, click **Identify**,
   and choose hardware channel 1 or 2. Send replaces the corresponding volatile
   edit memory. Select **Enable output** only when you want the output active.
4. The result gives the verified memory, point count, repetition frequency and
   output state. In a two-channel setup, send each channel separately. A scope
   on the generator outputs can verify the delivered levels and timing.

## Transfer

The adapter takes the bridge's selected-channel version 1 document. It uses
`waveform.values` in volts and `AWG.frequencyHz` in whole records per second.
It maps the voltage interval to unsigned DAC codes 0–16382 and writes one
big-endian 16-bit IEEE 488.2 definite-length block using
`TRAC:DATA EMEM1,` or `TRAC:DATA EMEM2,`. Binary readback verifies every
word. The adapter sets amplitude, offset, normal polarity and repetition rate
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

After installation, run `python -m unittest discover -s adapters/tek-afg31252/tests`
from the checkout. These tests use a simulated VISA session.
