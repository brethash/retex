# Test plan

This is the test strategy for the manifest-driven pipeline, organized by layer: from
fast stage checks, to the gates that must fail on bad input, to the device-only sign-off
that the simulator can't cover. Each test states **what it proves** and the **expected
result**.

retex ships no test character, because marketplace assets can't be redistributed. Run
these against your own character. The ✅ marks below were verified during development
against the reference character (a 4-outfit, 4-clip skinned UE character with a held
prop and a modular kilt).

Legend: ✅ verified during development · 📱 device-only (the simulator can't render idle
volumetric animation) · ⏳ run on demand / not yet automated.

---

## 0. Environment preflight

| # | Test | Command | Expect | Proves |
|---|------|---------|--------|--------|
| 0.1 ✅ | Doctor OK | `retex.sh doctor` | `=== doctor: OK ===`; `usd-core`, the six USD tools, Blender and `swiftc` all `OK` | The reproducibility surface is present |
| 0.2 ✅ | Doctor fails loudly | `RETEX_USD_PYTHON= retex.sh doctor` with no `.retex-venv` | Exit 1; prints the `python3 -m venv …/.retex-venv && … pip install usd-core` bootstrap hint | A missing interpreter is caught, not silently skipped |

---

## 1. Stage tests (Blender and USD, no full pipeline)

| # | Test | Command | Expect | Proves |
|---|------|---------|--------|--------|
| 1.1 ✅ | prep flags parse | `Blender --background --python blender/prep_scene.py -- --help` | Usage lists `--modular`, `--modular-audit`, `--chest-bones`, `--probe-bones` and the original flags | The new flags are additive and non-breaking |
| 1.2 ✅ | Modular import | `retex.sh prep … --modular SKM_dress.fbx` | The piece rebinds to `root`; the imported armature and empties are deleted; the mesh is renamed `*_modular` and survives dedup | Modular assembly works |
| 1.3 ✅ | Modular audit | `retex.sh prep … --modular-audit modular/` | `[retex] AUDIT` lines classify each `SKM_*.fbx` as COVERED/MISSING/CHECK; exit 0; nothing saved | Pieces can't be silently dropped |
| 1.4 ⏳ | Chest-bone guard | `--prop-grip …` on a rig with no `spine_*`/`pelvis` | Clear `[retex] ERROR no chest bone found`, non-zero exit (not a crash) | A non-UE skeleton fails legibly |
| 1.5 ⏳ | Probe-bone warning | `--bake-transforms` on a rig missing the probe bones | `[retex] WARNING … probe bones … NONE present`, then continues | The bake safety check degrades loudly |
| 1.6 ✅ | Conform detects skinned | `glb2usdz.sh <skinned>.glb …` | `skinned asset … conformance is mandatory`; skeleton fix and 30 fps run **without** `--prim-name` | The mandatory fixes are default and decoupled |
| 1.7 ✅ | Conform skips rigid | `glb2usdz.sh <static>.glb` with no `usd-core` | Succeeds (`usd-core` is only mandatory for skinned assets) | Rigid assets are unaffected |
| 1.8 ✅ | normalize_prim skeleton-only | `normalize_prim.py in out -` | Skeleton fix runs; root prim unchanged | Skeleton repair is decoupled from rename |
| 1.9 ✅ | Local venv auto-detected | `glb2usdz.sh <skinned>.glb …` with `RETEX_USD_PYTHON` unset and a `.retex-venv` present | Conform runs with the local venv | Setup needs no environment variables |

---

## 2. Gate tests (the safety net: they must fail on bad input)

| # | Test | Command | Expect | Proves |
|---|------|---------|--------|--------|
| 2.1 ✅ | Hard fail: skinned with no `usd-core` | Skinned `.glb`, no `RETEX_USD_PYTHON`, no `.retex-venv` | Exit 65 **before** writing output, with a clear error | A green-but-broken skinned USDZ can't ship |
| 2.2 ✅ | Verify PASS | `verify_usdz.sh <master> --min-height 1.2 --max-height 2.5` | `{"pass":true,"height":1.99,"anim":"default subtree animation",…}`, exit 0 | Correct clip, scale and skeleton |
| 2.3 ✅ | Verify height fail | Same, with `--max-height 1.8` | `pass:false … height … above --max-height`, exit 2 | Catches the 100× skinned-scale bug that usdchecker and usdrecord miss |
| 2.4 ✅ | Verify cross-file bind | `verify_usdz.sh <master> --clip <clip>` | `clip_bind:true`, exit 0 | Donor clips bind (shared prim name and skeleton repair). Manual; not yet part of the manifest build |
| 2.5 ✅ | Verify negative control | `verify_usdz.sh <rigid, non-skinned>.usdz` | `pass:false … no ModelEntity descendant with skeletal content`, exit 2 | The gate discriminates; it isn't a rubber stamp |
| 2.6 ✅ | Strict materials | An outfit with a renamed or missing texture set | Orchestrator exit 71, `fell back to gray … NOT in fallback_expected` | Silent gray regressions fail the build |
| 2.7 ✅ | Crushed assertions | `glb2usdz.sh --crush` | The crushed file exists, is `< master`, and passes `--arkit`; a real `usdcrush` failure surfaces | The shipped variant is validated |
| 2.8 ✅ | expect-height wired | `glb2usdz.sh … --expect-height 5.0:6.0` | Build FAILS (gate rejects), exit 65 | The gate is enforced in the build, not advisory |
| 2.9 ⏳ | Fallback color override | Outfit build with `texture_conventions.fallback_overrides` | Report keeps `status:"fallback"` and adds `fallback_color_srgb`; the baked USD `diffuseColor` is that outfit's color, **not** 0.5 gray; counts and baseline unchanged | Hand-picked fallback colors apply without affecting coverage accounting |
| 2.10 ✅ | Placeholder manifest | `retex.sh manifest examples/character.example.json` | Exit 66, `source.blend not found` before any stage runs | Unedited manifests fail fast |
| 2.11 ✅ | App bundle needs a destination | `--app-bundle` with no `--app-bundle-dir` and no `output.app_bundle_dir` | Exit 64 with a clear message | Output never lands in a guessed location |
| 2.12 ✅ | Asset refs stay contained | A USD layer whose texture ref is absolute or uses `../` (packaging and crush-repair steps) | Exit 65, `asset refs point outside …`; no file outside the work dir is renamed or packaged | An untrusted input asset can't touch files elsewhere on disk |
| 2.13 ✅ | Package members stay contained | `normalize_prim.py` on a USDZ with a `../x` member | Exit 1, `unsafe member path in package`; no output written | A crafted USDZ can't pull outside files into the output |

---

## 3. Integration: manifest-driven build

| # | Test | Command | Expect | Proves |
|---|------|---------|--------|--------|
| 3.1 ✅ | Single outfit | `retex.sh manifest assets/<asset>.json --outfit 2 --no-clips` | Exit 0; modular piece present; expected rebuilt/fallback counts; verify pass | The full data-driven path, including modular assembly from the raw source |
| 3.2 ✅ | Visual parity | `usdrecord` the crushed USDZ for an outfit | Matches the previously hand-built asset | The manifest reproduces the shipping asset |
| 3.3 ✅ | Full build and bundle | `retex.sh manifest assets/<asset>.json --app-bundle` | Every outfit and clip built and every verify passes; masters, clips and `<asset>.skin.json` written to the bundle folder | One command replaces a page of remembered flags |
| 3.4 ✅ | Contract emission | Inspect `<asset>.skin.json` | Clips (track, role, asset), outfits and runtime match the manifest | The app ↔ pipeline contract comes from one source |

---

## 4. In your app

| # | Test | How | Expect | Proves |
|---|------|-----|--------|--------|
| 4.1 | Resources bundled | Build the app | The USDZs and `<asset>.skin.json` are in the app bundle | The contract ships |
| 4.2 | Simulator binding smoke test | Run in the simulator, load the character, tail the log | Zero `Failed to create skeleton`, zero `Cannot find a BindPoint`, no missing-clip messages | The assets load and bind; the contract's clip list resolves |
| 4.3 📱 | **Motion** | On device: play each clip for each outfit | The character animates, idles, and plays each clip; props stay attached; modular pieces present | The simulator **can't** verify motion. Record the manual sign-off in `baseline.device_dancing_verified` |

---

## 5. Regression: golden fixture

| # | Test | Command | Expect | Proves |
|---|------|---------|--------|--------|
| 5.1 ✅ | Baseline matches | Diff the current report against `<asset>.baseline.json` | No drift | The baseline is accurate |
| 5.2 ⏳ | check-golden | `retex.sh check-golden assets/<asset>.json` (about 15 minutes for 4 outfits and 4 clips) | Rebuilds, diffs the report against the baseline, exit 0 | **Every script change is canary-tested against a shipping asset.** Not yet in CI |

---

## 6. New-character dry run (the real acceptance test)

This proves that a *second* character needs only a config file plus textures: no code
edits and no remembered commands. Follow [onboarding.md](onboarding.md):

1. ⏳ Drop in the textures and modular FBXs; run `prep … --modular-audit`.
2. ⏳ Copy `examples/character.example.json` to `assets/<new>.json` and edit the fields.
3. ⏳ `retex.sh doctor`, then `retex.sh manifest assets/<new>.json --app-bundle`.
4. ⏳ Load the new `<new>.skin.json` in the app.
5. 📱 Device motion sign-off.

**Acceptance:** steps 1–3 touch no `.py`, `.sh` or `.swift` file, and the verify gate
passes, or fails with an actionable reason: wrong scale → height band; renamed clip →
missing track; missing texture → strict fallback.
