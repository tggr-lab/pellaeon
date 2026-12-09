# Rhodopsin activation by light

Rhodopsin is the light receptor in rod cells. Retinal binds Lys296, and Glu113 is the counterion in the dark (Sakmar et al. 1989; Zhukovsky and Oprian 1989). After one photon isomerizes retinal, the salt bridge breaks and helix 6 swings outward to expose the G protein binding site (Farrens et al. 1996; Choe et al. 2011). Compare dark-state rhodopsin (PDB 1U19; Okada et al. 2004) with active Meta II (PDB 3PXO; Choe et al. 2011) in ten steps. In the last one you watch the switch happen.

The page is one chat of 21 requests and needs Pellaeon 0.3.2 or later. Every picture is a screenshot taken right after the request above it, in a ChimeraX window of 1200 by 800 pixels, and the commands are the ones Pellaeon ran (the movies were saved to another folder in the test). We ran the whole chat eight times with a free Gemini key (`gemini-flash-lite-latest`): seven runs did every request as shown; in the eighth the model wrote 3.44 Å for a distance of 3.449 Å in step 5. One run with GPT-6 Luna also did every request. The full chat has not been run on local models. A different model can choose other colors or another zoom, so your screen may differ in detail.

### 1. Open the dark state

> Open PDB entry 1u19 and delete chain B.

> Hide the ligands and ions, make the background white, and use soft lighting with silhouettes.

> Turn the view so we look from the side, with the helices standing upright.

```
open 1u19
delete /B
hide ligand | ions
set bgColor white
lighting soft
graphics silhouettes true
```

1U19 contains two copies of dark-state rhodopsin. Keep one: the morph in step 9 needs a single chain in each structure. The retinal counts as a ligand and is hidden too; step 2 brings it back. The side view comes from Pellaeon's `view_axis` tool, which turns the long axis of the receptor upright.

![1U19 chain A on a white background](img/rhodopsin/s1_open.webp)

### 2. Find the retinal-binding lysine

> Which residue is at position 296 of chain A?

Lys296. Pellaeon uses the structure's own numbering: the chain starts with an acetyl cap numbered 0, so the 296th letter of the sequence is Ala295.

> Show Lys296 and the retinal as sticks and color the retinal gold.

```
show #1/A:296 atoms
style #1/A:296 stick
show :RET atoms
style :RET stick
color :RET gold
```

![Lys296 and the gold retinal inside the helix bundle](img/rhodopsin/s2_lys296.webp)

### 3. Find the conserved motif

> Where is the NPVIY motif in chain A?

The sequence search places NPxxY at residues 302 to 306, at the end of helix 7. This conserved motif changes its contacts with helix 8 on activation (Fritze et al. 2003).

> Color the NPVIY motif red.

```
color #1/A:302-306 red
```

![The NPVIY motif in red, residues 302 to 306](img/rhodopsin/s3_npxxy.webp)

### 4. Open and superimpose the active state

> Now open 3pxo, the active Meta II state, and superimpose it on the first structure.

```
open 3pxo
matchmaker #2 to #1
```

Most of the receptor stays in place. RMSD is 1.22 Å over 235 pruned pairs and 2.92 Å over all 326.

> Hide the ligands in 3pxo, then color the dark state (#1) light blue and the active structure (#2) orange.

```
hide #2 & ligand
color #1 light blue
color #2 orange
```

![Dark state (light blue) and Meta II (orange) superimposed](img/rhodopsin/s4_superimpose.webp)

### 5. The retinal pocket

> Show the retinal, Lys296 and Glu113 as sticks in both structures.

> Make the cartoons 70% transparent and zoom in on the retinal pocket.

```
show #1/A:296,113,RET atoms
style #1/A:296,113,RET stick
show #2/A:296,113,RET atoms
style #2/A:296,113,RET stick
transparency #1 #2 70 target c
view :RET
```

![The retinal pocket of both structures through transparent cartoons](img/rhodopsin/s5_pocket.webp)

### 6. Measure the salt bridge

> Show the distances from Lys296 NZ to Glu113 OE1 and OE2 in each structure. Which is closest?

```
distance #1/A:296@NZ #1/A:113@OE1
distance #1/A:296@NZ #1/A:113@OE2
distance #2/A:296@NZ #2/A:113@OE1
distance #2/A:296@NZ #2/A:113@OE2
```

| | NZ to OE1 | NZ to OE2 |
|---|---|---|
| Dark (1U19) | 3.71 Å | **3.45 Å** |
| Meta II (3PXO) | **5.29 Å** | 6.83 Å |

The salt bridge spans 3.45 Å from NZ to OE2 in the dark. In Meta II the closest oxygen is 5.29 Å away. Asked to "measure" instead of "show", a model may compute the distances without drawing them.

![Four distance lines between Lys296 and Glu113](img/rhodopsin/s6_saltbridge.webp)

### 7. Measure the helix 6 shift

> Measure the distance between the CA atoms of residue 251 in the two structures.

The shift is 7.08 Å at residue 251, near the cytoplasmic end of helix 6, which swings out on activation.

### 8. Color by residue displacement

> Make the cartoons solid again, then color the active structure by how far each residue moved from the dark state, and tell me which residue moved the most.

Pellaeon makes the cartoons opaque, colors 3PXO by CA shift from grey (no shift) through gold and orange to red (6 Å or more), adds a color key and hides the dark structure. 91 of 326 residues moved more than 2 Å. The largest shift, 15.0 Å, is at Gln236, where helices 5 and 6 meet. In the dark state it is in a loop; in Meta II it ends a longer helix 5. `show #1 models` brings the dark structure back.

![3PXO colored by how far each residue moved, with the color key](img/rhodopsin/s8_moved.webp)

### 9. Morph between the states

> Make a morph from #1 to #2.

```
morph #1,2
coordset #6 1,51
```

The morph is a new model that plays once and stops at the active state. Its number depends on what is already open (here #6), so the requests below call it "the morph". ChimeraX hides the two input structures, and Pellaeon hides the color key with them.

> Record a movie of the morph playing and save it as ~/Desktop/rhodopsin_morph.mp4

```
movie record
coordset #6 1,51
wait 51
movie encode ~/Desktop/rhodopsin_morph.mp4
```

Pellaeon asks for confirmation because `movie` writes a file.

The morph is a straight-line interpolation between the two structures, not a simulation of the real pathway.

![The morph in its starting colors](img/rhodopsin/s9_morph.webp)

### 10. Watch it happen

Color and measure the morph like the other structures, turn it on its side and record it again. Colors stay fixed; distances update each frame.

> Color the morph by how far each residue moved from #1.

> Show the retinal, Lys296 and Glu113 as sticks in the morph.

> Show the distances from Lys296 NZ to Glu113 OE1 and OE2 in the morph, so they change as it plays.

> Turn the view so we look at the morph from the side, with the helices standing upright.

> Record a movie of the morph playing and save it as ~/Desktop/rhodopsin_final.mp4

```
coordset #6 1
movie record supersample 3
coordset #6 1,51
wait 51
movie encode ~/Desktop/rhodopsin_final.mp4 quality high
```

![The morph from the side, colored by displacement](img/rhodopsin/s10_side.webp)

The red cytoplasmic end of helix 6 swings out, and Gln236, at the junction of helices 5 and 6, moves 15.0 Å. Inside, the distances go from 3.71 and 3.45 Å in the dark to 5.29 and 6.83 Å in Meta II; the closest oxygen changes from OE2 to OE1 as the salt bridge breaks.

<!--VIDEO rhodopsin/rhodopsin_morph | The movie Pellaeon recorded in step 10: the morph from the dark state to Meta II, colored by how far each residue moved. | Rhodopsin morphing from the dark state to Meta II, colored by displacement, 2 seconds-->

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
