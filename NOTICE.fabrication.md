# Fabrication profile sources

Tweakie’s standard rigid FR-4 profiles use the published [JLCPCB rigid PCB capabilities](https://jlcpcb.com/capabilities/Capabilities). The profile variants and KiCad rule expressions were compared with [Cimos/kicad-druid at revision 8af046d6a1839320a360a4b6790ac11eb27a78ae](https://github.com/Cimos/kicad-druid/commit/8af046d6a1839320a360a4b6790ac11eb27a78ae). The pinned [JLCPCB.toml](https://github.com/Cimos/kicad-druid/blob/8af046d6a1839320a360a4b6790ac11eb27a78ae/capabilities/JLCPCB.toml) has SHA-256 `1088e7ad23a14692be64b4c8d322362cdcbe2664c980b0d9361cef78e6a72f61`.

| Published feature | Tweakie treatment |
| --- | --- |
| Track width and spacing by stackup | Native KiCad rules for width and electrical clearance, plus physical spacing on plotted copper. |
| Same-net track spacing | Plotted copper check with track and net identity. KiCad’s ordinary clearance does not measure it. |
| Pad sizes and spacing, via diameters, annular rings, plated drills and slots, hole and routed-edge clearance | Named KiCad profile checks where the native objects identify the feature. Plated-pad hole spacing is checked separately from mechanical or mixed holes. |
| Visible legend height, stroke width and clearance to mask openings | Native KiCad advisory findings. Confirm clipping and legibility in the imaging preview. |
| NPTH pad annular ring | Advisory only. The published recommendation assumes copper surrounds the mechanical hole. |
| Impedance, controlled drilling, special stackups, depanelization, color and finish dependencies, irregular pads and assembly | Manual order review. |

When a board has authored copper thicknesses, Tweakie compares them with nominal 35 µm and 18 µm for the supported 1 oz and 0.5 oz layers. The ±2.5 µm matching band is for recognising nominal CAD entries. A board without authored copper thickness uses the selected profile as a declaration of the intended order. Manufacturing thickness stays unverified. JLCPCB publishes the default 0.5 oz inner copper and does not give a different minimum track width or spacing for these supported inner layers.

The Druid rules include inferred mixed-hole clearance, cost-avoidance heuristics, BGA and impedance assumptions, and an older pad-to-track value. Tweakie leaves those in the comparison source. Profile checks use the current published pad-to-track figure and separate native process rules from legibility guidance. The original project and its custom rules are checked independently and remain intact.

## kicad-druid license

```text
MIT License

Copyright (c) 2023 Cimos

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
