# Bake a 3D model into texture maps

`3d.texture.bake` draws the colour, the soft shade (ambient occlusion), the roughness, the metallic values, the bumps
and the glow of a model into pictures that all share one layout. You get the pictures, and the model with these pictures
on it, for a game engine, the web or AR.

```sh
bin/cw run 3d.texture.bake robot.glb -o baked/
bin/cw run 3d.texture.bake robot.glb --size 1024 --quality fast -o baked-web/
```

On Windows, use `bin\cw.cmd` instead of `bin/cw`.

Each command makes two files: `robot.mesh.glb`, the model, and `robot.maps.zip` with six pictures:

| File | What it shows | Place in a glTF material | Colour space |
| --- | --- | --- | --- |
| `base_color.png` | The colour, and the opacity if the model has see-through parts | Base colour | sRGB |
| `occlusion.png` | Where the model shades itself: white is open, black is closed in | Occlusion, red channel | Linear |
| `roughness.png` | Shiny is black, dull is white | Metallic-roughness, green channel | Linear |
| `metallic.png` | Metal is white | Metallic-roughness, blue channel | Linear |
| `normal.png` | Which way the bumps lean: green is up (+Y), and light blue is flat | Normal | Linear |
| `emissive.png` | What glows, and in which colour; all else is black | Emissive | sRGB |

The model itself holds two new pictures: the colour, and one with the occlusion, roughness and metallic in its red,
green and blue channels. Its bumps and its glow keep their old pictures.

`normal.png` holds the bumps with their strength, turned to the shared layout. Its directions follow MikkTSpace, the
standard of game engines, or the tangents of the file where these still fit. It is flat where the bumps of the model
have to stay as they are: on brushed metal, where a clear coat or another look of the part has bumps of its own, where a
movement changes them, and where their picture cannot be opened.

`emissive.png` holds the picture of the glow times its colour, but not how strong a lamp is. Where a movement changes
the colour or the strength of a glow, it holds the picture before it is multiplied by them, and white if there is none.
It is black also where a movement shifts the picture of the glow, and where that picture cannot be opened.

The input can be GLB, STL or PLY, an OBJ that names no colour file (`.mtl`), or a glTF that holds everything inside. An
OBJ that names one, or a glTF that needs other files next to it, has to be exported as GLB first. The result is always
a GLB.

## What stays the same

- Parts, bones, movements, cameras and notes stay, and so do extensions that the bake does not know. "Limits" and
  "Rare cases" name the few movements that do not.
- Bumps and glow keep their own pictures on their old layout in the GLB.
- Colours painted on corners go into the picture, but only the first set of them. If the file has more sets, they stay,
  and the first one becomes plain white.
- If a file holds several looks to choose from, the maps belong to the one that it opens with. The others keep
  their own pictures, but not colours painted on corners.

## Which settings for which job

The size saves the most time, so choose it first:

- `--size 1024` is enough for the web, a phone or a small object on a page. Each map has a quarter of the pixels of the
  default, and the scene below took 15 seconds, not 38.
- `--size 2048`, the default, is for a finished model that is seen on a monitor.
- `--size 4096` is for a model that is seen from very near. It needs about 2.6 GB of memory.

Twice the size takes two to three times as long, and from 2048 to 4096 about four times.

| `--quality` | For | What you see | Seconds at 1024 | At 2048 | At 4096 |
| --- | --- | --- | --- | --- | --- |
| `draft` | A look while you work | Clear grain, and borders a little rough | 3 | 8 | 35 |
| `fast` | The web or AR, seen on a phone | On a monitor a trace of grain in dark places | 10 | 26 | 113 |
| `clean` (default) | A finished model on a monitor, also close up | No grain at normal size | 15 | 38 | 161 |
| `finest` | Dark, tight models, or maps to work on | No grain for a keen eye either | 47 | 95 | 440 |

The seconds are rough, for an open scene of 5,500 triangles on four threads of a laptop with an M4 Pro. A model that
nothing shades, such as a cube, is done sooner: it took 4 seconds with the defaults.

For each pixel of the occlusion `draft` shoots 8 rays, `fast` 32, `clean` 64 and `finest` 256. Smaller maps get more,
since their pixels are seen larger: twice as many up to 1448 pixels, and four times as many up to 724.

- On that scene and on a dark one, `clean` differed from `finest` by 0.3 and 1.2 of 255 on average at 1024 pixels, and
  by 52 at most in a single pixel.
- The model brings a good shade of its own: `--occlusion keep` takes less than half the time.
- If the model keeps its layout, a size above that of its own pictures adds no detail to them, only to the shade.
- Only `finest` also tries to pack the pieces of a new layout by their outlines, which can leave more pixels for each.
  That takes a few seconds for ordinary models, but can take more than a minute for a few very jagged pieces.

## Layout

- `--layout auto` keeps the model's own layout if every surface has room on it and none shares a pixel with one that
  looks different. Mirrored halves on one place look the same, so they stay, and a picture that is turned, repeats or
  uses another layout is no reason for a new one. A picture that lies on the kept layout
  as it is and has the size of the maps comes back pixel by pixel.
  `auto` makes a new layout if a part has none, if a corner lies outside the picture, if a surface has no area in it, if
  the layout is smaller than a pixel, if surfaces that look different share pixels, or if the surfaces of the layout add
  up to more than 16 times the picture.
- `--layout keep` is for pieces that lie on each other on purpose, such as mirrored halves. They share their pixels: the
  surface drawn last gives the value, and all of them show it. It is refused if a part has no layout, if a corner lies
  outside the picture, or if the surfaces of the layout add up to more than 16 times the picture.
- `--layout new` always makes a new one.
- `--gap` is the room between two pieces of a new layout, 16 pixels if nothing is said. It gets smaller where it would
  take too much room from the pieces, as with very many pieces or small maps. The margin drawn around each piece is half
  of it, at least one pixel, with a kept layout as well.

## Warnings

`bin/cw run` prints a warning in these cases. The files are made all the same.

- **The model's own layout was replaced**, and why. The maps fit the new layout, so there is nothing to do, unless you
  have pictures outside the file that were made for the old one.
- **A part gets many times fewer pixels than its own colour picture has for it.** A large old picture, or one that
  repeats, loses its fine detail in the maps. Choose the size that the warning names, if it names one. It is an
  estimate: a wide `--gap` leaves less room for the pieces, and a larger size may be needed.
- **Pieces are too small for a pixel**, with their share of the surface. They may show the colour around them. Choose a
  larger `--size`, up to 4096.
- **Pixels are used by surfaces that look different there**, in their materials, in the colours of their corners or in
  the places of their pictures. This comes only with `keep`. Where such surfaces share a place, all show the look of one
  of them. Choose `auto` or `new`.

## Occlusion

`--occlusion` says where the shade comes from:

| `--occlusion` | What the map holds | If the model has an occlusion picture already |
| --- | --- | --- |
| `bake` (default) | A fresh shade | The darker of the two counts at each pixel, so nothing is shaded twice |
| `keep` | Only what the model brings, white where it brings nothing | It stays as it was made, with its strength |
| `none` | White, and the materials name no occlusion | It is left out, and the run says so |

- The artist's shade is good: `--occlusion keep`. The engine makes its own: `--occlusion none`. The shade takes most of
  the time of a run, so both are more than twice as fast. `--reach` and `--near` then do nothing.
- With `keep` the run says so if no part has an occlusion picture that it can read. With `none`, another look that the
  file holds keeps its own picture.
- `--quality` says how many rays look for nearby surfaces, and so how clean the shade is. "Which settings for which
  job" tells the levels apart. Nothing is smoothed afterwards, so that a thin crease stays thin.
- `--reach` says how far a surface looks for others that shade it, as a share of the model's longest side. The shade
  fades out over this distance: a wide roof leaves 19% of the light at a tenth of the reach, 44% at a quarter, 75% at
  half, and all of it from the reach on. The default, 0.1, gives broad, soft shade. A smaller one keeps it closer to the
  creases.
- With many small things in one scene, the longest side is that of the whole scene. On a table of 4 m, even the smallest
  `--reach`, 0.01, is 4 cm. If that is too far for the things on it, bake each in a file of its own.
- A mesh on bones is baked alone, in its stored pose. Other parts do not shade it, it shades no other part, and
  `--reach` and `--near` are shares of its own longest side.
- Hard and smooth edges follow the file. A sheet that is seen from both sides gets the shade of its front.
- See-through parts let light through, and so does glass (a material with transmission), also when it is coloured or
  thick. Only the share of the material that is not metal counts as glass.

Parts closer together than `--near` do not shade each other. So a decal, or a painted line on its own strip, leaves no
black under it. The default is a ten-thousandth of the longest side: 0.4 mm on a table of 4 m. Raise it for decals that
float higher. The price is the shade that close to every crease: at 256 pixels, 0.01 turned the first row of
pixels at the foot of a wall white and made the second much lighter. Even with 0, surfaces closer than a
hundred-thousandth of the longest side do not shade each other.

Where one part stands exactly on another, the top and the sides of that part shade the surface hidden under it. Under a
plate half as thick as the reach 75% of the light is left, under a thinner one or a table leg less.

## When you use the result

- Bake before you compress a model. One with mesh compression is refused, and so is one in which a picture that
  goes into the maps is packed only for graphics cards.
- The colour, roughness and metallic factors are 1 afterwards. Code that sets them now multiplies the maps.
- The materials are not merged, so the number of draws does not get smaller.
- A light map on top that holds the same soft shade darkens the model twice.
- Other layouts keep their numbers. With a new layout, the old first one moves to the first free number if a picture
  still uses it. If none does, it is left out.
- The pictures in the ZIP count from the top left, as the layout in the GLB does.
- Uncompressed and with their smaller copies, the two new pictures take about 11 MB of graphics memory at 1024
  pixels, 45 MB at 2048 and 179 MB at 4096.

## Limits

- The bake reads only what the file holds. Turn patterns that a 3D program computes into pictures before you export.
- Save the pictures of the model as PNG, JPEG or WebP. BMP, PSD, SGI, TGA and TIFF work too. A picture whose true size
  cannot be told before it is opened is refused (`picture.unreadable`): AVIF, HEIC, DDS, JPEG 2000, HDR or EXR. An AVIF
  is refused also when the file names a plain PNG as its fallback.
- A picture with more pixels than 8192 by 8192 is refused as well. Both rules are for the pictures that the bake reads,
  not for bumps and glow.
- A model with more than a million triangles is refused. Make it lighter in a 3D program first. For a model without
  pictures, bones and movements, `3d.mesh.decimate` does it too.
- A scan that falls into too many pieces for the maps is refused. Choose a larger `--size`, or make it lighter.
- There is no normal map for the new layout.
- Parts that move against each other keep the shade of the pose in the file. Bake them apart if that shows. Shape keys
  are not followed: the shade is that of the shape without them, also where the file sets one.
- In a GLB or glTF, a part without a material is baked as metal, since the format says so. After `3d.uv.unwrap` the same
  part is no metal. If the part is not metal, give it a material that says so.
- A movement that changes a baked value of a material that the parts show, such as its colour, is refused
  (`model.animated-material`). Bake the model without that movement.

## Rare cases

- If a mesh is used several times, the first copy decides the shade for all. The others shade it, but copies made by the
  instancing extension do not. Neither do parts that only another scene of the file shows.
- A part that the file hides (`KHR_node_visibility`) still shades the others. Take it out before the bake.
- A copy that is pressed flat or to a point (a scale of 0) casts no shade on other parts. A part whose only copy is
  pressed flat gets no shade from other parts either.
- The bake looks through up to 64 clear layers. What lies behind more of them casts no shade.
- Movements of the first set of corner colours are left out. With a new layout, a movement of the old first layout
  stays only if a picture still uses that layout.
- With the old specular-glossiness extension, a viewer that reads it keeps the shine from there and gets the baked
  colour and occlusion. Any other viewer gets one minus the glossiness as roughness, and metallic 0.
