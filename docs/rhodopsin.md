# Rhodopsin activation by light

Rhodopsin is the light receptor in rod cells. Retinal binds Lys296, and Glu113 is the counterion in the dark (Sakmar et al. 1989; Zhukovsky and Oprian 1989). After one photon isomerizes retinal, the salt bridge breaks and helix 6 swings outward to expose the G protein binding site (Farrens et al. 1996; Choe et al. 2011). Compare dark-state rhodopsin (PDB 1U19; Okada et al. 2004) with active Meta II (PDB 3PXO; Choe et al. 2011) in ten steps. In the last one you watch the switch happen.

We tested the requests with a free Gemini key (`gemini-flash-lite-latest`) and local models `gemma4:12b` and `gemma4:e4b`. For the smallest model, specify PDB entries, atom names and model numbers. Larger models also follow looser wording ("open 1u19, rhodopsin in the dark state", "morph from the dark structure to the active one"). Step 10 and the movie request were tested on Flash-Lite and on GPT-6 Luna only.

### 1. Open the dark state

> Open PDB entry 1u19 and delete chain B.

```
open 1u19
delete #1/B
```

1U19 contains two copies of dark-state rhodopsin. Keep one: the morph in step 9 needs a single chain in each structure.

![1U19 chain A as a cartoon](img/rhodopsin/s1_open.webp)

### 2. Find the retinal-binding lysine

> Which residue is at position 296 of chain A?

Lys296. Pellaeon uses the structure's own numbering: the chain starts with an acetyl cap numbered 0, so the 296th letter of the sequence is Ala295.

![Lys296 and the retinal bound to it](img/rhodopsin/s2_lys296.webp)

### 3. Find the conserved motif

> Where is the NPVIY motif in chain A?

The sequence search places NPxxY at residues 302 to 306, at the end of helix 7. This conserved motif changes its contacts with helix 8 on activation (Fritze et al. 2003).

![The NPVIY motif, residues 302 to 306, at the end of helix 7](img/rhodopsin/s3_npxxy.webp)

### 4. Open and superimpose the active state

> Now open 3pxo, the active Meta II state, and superimpose it on the first structure.

```
open 3pxo
matchmaker #2 to #1
```

Most of the receptor stays in place. RMSD is 1.22 Å over 235 pruned pairs and 2.92 Å over all 326.

![Dark state (blue) and Meta II (orange) superimposed](img/rhodopsin/s4_superimpose.webp)

### 5. The retinal pocket

> Show the retinal, Lys296 and Glu113 as sticks in both structures.

```
show #1-2:RET,296,113 atoms
style #1-2:RET,296,113 stick
```

![Retinal, Lys296 and Glu113 in both structures](img/rhodopsin/s5_pocket.webp)

### 6. Measure the salt bridge

> Measure the distances from Lys296 NZ to Glu113 OE1 and OE2 in each structure. Which is closest?

| | NZ to OE1 | NZ to OE2 |
|---|---|---|
| Dark (1U19) | 3.71 Å | **3.45 Å** |
| Meta II (3PXO) | **5.29 Å** | 6.83 Å |

The salt bridge spans 3.45 Å from NZ to OE2 in the dark. In Meta II the closest oxygen is 5.29 Å away. Atom names (NZ, OE1, OE2) worked across the tested models. Larger models also handled "the closest distance between Lys296 and Glu113's side-chain oxygens".

![Lys296 NZ to the nearest Glu113 oxygen: 3.45 Å in the dark, 5.29 Å in Meta II](img/rhodopsin/s6_saltbridge.webp)

### 7. Measure the helix 6 shift

> Measure the distance between the CA atoms of residue 251 in the two structures.

The shift is 7.08 Å at residue 251, near the cytoplasmic end of helix 6, which swings out on activation.

![Residue 251 CA in both structures, 7.08 Å apart](img/rhodopsin/s7_tm6.webp)

### 8. Color by residue displacement

> Color the active structure by how far each residue moved from the dark state, and tell me which residue moved the most.

Pellaeon superimposes the structures and colors 3PXO by CA shift from grey (no shift) through gold and orange to red (6 Å or more). 91 of 326 residues moved more than 2 Å. The largest shift, 15.0 Å, is at Gln236, where helices 5 and 6 meet. In the dark state it is in a loop; in Meta II it ends a longer helix 5. The dark structure is hidden so the colors are easy to see; `show #1 models` brings it back.

![3PXO colored by how far each residue moved; Gln236 moved most](img/rhodopsin/s8_moved.webp)

### 9. Morph between the states

> Make a morph from #1 to #2.

```
morph #1,2
```

Model #3 plays once and stops at the active state.

Save the morph as a movie.

> Record a movie of #3 playing and save it as ~/Desktop/rhodopsin_morph.mp4

```
movie record
coordset #3 1,51
wait 51
movie encode ~/Desktop/rhodopsin_morph.mp4
```

Pellaeon asks for confirmation because `movie` writes a file.

The morph is a straight-line interpolation between the two structures, not a simulation of the real pathway.

![A frame halfway through the morph](img/rhodopsin/s9_morph.webp)

### 10. Inspect the morph

Color and measure the morph like the other structures. Colors stay fixed. Distances update each frame.

> Color #3 by how far each residue moved from #1.

> Show the retinal, Lys296 and Glu113 as sticks in #3.

> Measure Lys296 NZ to Glu113 OE1 and OE2 in #3.

> Play #3 again.

```
coordset #3 1,51
```

The red cytoplasmic ends of helices 5 and 6 swing out. At their junction, Gln236 moves 15.0 Å. Retinal straightens in the pocket. Distances go from 3.71 and 3.45 Å in the dark to 5.29 and 6.83 Å in Meta II. The closest oxygen changes from OE2 to OE1 as the salt bridge breaks.

<!--VIDEO rhodopsin/rhodopsin_morph | The morph colored by how far each residue moved, from the dark state to Meta II and back. | Rhodopsin morphing from the dark state to Meta II and back, colored by displacement, 6 seconds-->

<!--VIDEO rhodopsin/rhodopsin_pocket | The retinal pocket during the morph. The two distances are shown in the corner here; in ChimeraX each dashed line carries its own label, and the two labels overlap. | The retinal pocket during the morph, 6 seconds-->

## See also

Rhodopsin is a class A GPCR. To compare active and inactive structures across human class A GPCRs, see [GPCompaRe](https://tggr-lab.github.io/GPCompaRe/).

## References

**Structures** (PDB data are CC0):

- 1U19: Okada T, et al. The retinal conformation and its environment in rhodopsin in light of a new 2.2 Å crystal structure. *J Mol Biol* 342:571 (2004). [doi:10.1016/j.jmb.2004.07.044](https://doi.org/10.1016/j.jmb.2004.07.044)
- 3PXO: Choe HW, et al. Crystal structure of metarhodopsin II. *Nature* 471:651 (2011). [doi:10.1038/nature09789](https://doi.org/10.1038/nature09789)
- wwPDB consortium. *Nat Struct Biol* 10:980 (2003).

**Rhodopsin activation:**

- Glu113 as the counterion: Sakmar TP, Franke RR, Khorana HG. *PNAS* 86:8309 (1989), [doi:10.1073/pnas.86.21.8309](https://doi.org/10.1073/pnas.86.21.8309); Zhukovsky EA, Oprian DD. *Science* 246:928 (1989), [doi:10.1126/science.2573154](https://doi.org/10.1126/science.2573154).
- Helix movement on activation: Farrens DL, et al. *Science* 274:768 (1996), [doi:10.1126/science.274.5288.768](https://doi.org/10.1126/science.274.5288.768).
- The NPxxY motif: Fritze O, et al. *PNAS* 100:2290 (2003), [doi:10.1073/pnas.0435715100](https://doi.org/10.1073/pnas.0435715100).

**UCSF ChimeraX.** Molecular graphics and analyses performed with UCSF ChimeraX, developed by the Resource for Biocomputing, Visualization, and Informatics at the University of California, San Francisco, with support from National Institutes of Health. Meng EC, et al. *Protein Sci* 32:e4792 (2023).

Made with Pellaeon ([doi:10.5281/zenodo.23395411](https://doi.org/10.5281/zenodo.23395411)).
