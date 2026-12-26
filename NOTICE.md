# Notice

A project-wide redistribution license has not been selected for the RAVORA
case study. Repository visibility and a redistribution license are separate.

The RMS VAD adapter preserves the frame and noise-estimation method from the
author's [airband_ai VAD filter](https://github.com/yukimurata0421/airband_ai/blob/3cbfacca54554f4ae2229a23dcafbbb59e1be41a/scripts/vad_filter.py).
The [upstream readme](https://github.com/yukimurata0421/airband_ai/blob/3cbfacca54554f4ae2229a23dcafbbb59e1be41a/readme.md)
declares an MIT license.

The Ray v2, v3 and v4 character artwork and motion code are included for inspection and
local reproduction. The repository grants no separate redistribution license
for the character. See the [browser bundle notices](src/ravora/web/live/ray-v2/THIRD_PARTY.txt)
for PixiJS and its dependencies shared by all three bundles. The four fonts used in the v3 room and v4 desk
carry their own [copyright and license notices](src/ravora/web/live/ray-v3/FONTS-OFL.txt).
Plus Jakarta Sans is included under the
[SIL Open Font License](src/ravora/web/live/fonts/OFL.txt).

The snapshot excludes model weights, private recordings, conversation databases,
credentials and raw operational evidence. The live studio uses the speech filter
in the separately installed recognition library.

Optional libraries and SDKs are installed separately and retain their upstream
licenses. The local speech binding is reference code and does not bundle a speech
engine. The default replay uses a standard-library waveform fixture instead.

Review the project license and any asset-specific redistribution conditions before
publishing an open-source release. The dated
[local validation record](publication/validation.json) preserves the archive-stage
results; current repository and workflow state is available on the repository.

## News angles

[The BBC News Angle Dataset v1](https://doi.org/10.5281/zenodo.10470805),
British Broadcasting Corporation (2024), is available under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
The [Japanese angle definitions](src/ravora/news_angles_ja.py) retain the tag
names and categories from `tag_descriptions.csv`. The descriptions are
summarized and adapted in Japanese. The selection rules and questions were
written for this project. Article bodies and dataset examples are excluded.
The BBC does not endorse this implementation.
