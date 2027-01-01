# rail-dut rev A

![All five boards](../docs/five_boards.jpg)

KiCad 10 project of the board. Open `rail-dut.kicad_pro`.

- Four LM2596 channels with the same inductor, diode and capacitors. Channels 1 to 3 are fixed 5 V parts from TI, UMW and Tech Public. Channel 4 has the adjustable footprint for the part under test and is soldered by hand.
- Input 7 to 24 V. Run one channel at a time and set the matching jumper on J2.
- `fab/` has the Gerbers, BOM and placement as ordered from JLCPCB in November 2026.
- The 3D models of the Pico and the Keystone 5019 test loops are not included. The footprint of the test loops is only in the board file.
