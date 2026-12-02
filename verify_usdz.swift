// verify_usdz.swift — RealityKit hard gate for the retex pipeline.
//
// Loads a master USDZ via Entity.load and asserts, using the same animation
// selection a consuming app should use (see skeletalAnimation(from:) below):
//
//   (a) a skeleton was built — there is no direct RealityKit API for the sim
//       log's "Failed to create skeleton", so we approximate it: the loaded
//       entity has a ModelEntity descendant carrying skeletal content
//       (SkeletalPosesComponent / a mesh with skinning), availableAnimations is
//       non-empty, and visualBounds extents are non-degenerate;
//   (b) the SKELETAL animation exists — selected the way the app does:
//         availableAnimations.first { $0.name?.contains("subtree") == true }
//           ?? availableAnimations.last
//       (NOT .first — that is the non-deforming "global scene animation");
//   (c) visualBounds(relativeTo: nil) height (y extent) is within
//       [--min-height, --max-height] when provided (catches the 100x skinned
//       ancestor-scale bug, invisible to usdrecord/Hydra);
//   (d) with --clip <clip.usdz>: load the clip, take its skeletal animation
//       (same subtree selection), playAnimation it on the MASTER top-level
//       entity, and assert controller.isValid && controller.duration > 0.5
//       (catches "Cannot find a BindPoint" on cross-file bind).
//
// Prints exactly one JSON line:
//   {"pass":bool,"height":Float,"anim":String,"clip_bind":bool|null,"reasons":[...]}
// Exit 0 on pass, 2 on fail, 64 on usage error.


import Foundation
import RealityKit

// MARK: - Usage / argument parsing

let usage = """
usage: verify_usdz <master.usdz> [--clip <clip.usdz>] [--min-height M] [--max-height M]
  exit 0 = pass, 2 = fail, 64 = usage error
  prints one JSON line: {"pass",..,"height",..,"anim",..,"clip_bind",..,"reasons":[..]}
"""

func usageError(_ msg: String) -> Never {
    FileHandle.standardError.write(Data(("verify_usdz: " + msg + "\n" + usage + "\n").utf8))
    exit(64)
}

var masterPath: String?
var clipPath: String?
var minHeight: Float?
var maxHeight: Float?

do {
    var i = 1
    let args = CommandLine.arguments
    while i < args.count {
        let a = args[i]
        switch a {
        case "--clip":
            i += 1
            guard i < args.count else { usageError("--clip requires a path") }
            clipPath = args[i]
        case "--min-height":
            i += 1
            guard i < args.count, let v = Float(args[i]) else { usageError("--min-height requires a number") }
            minHeight = v
        case "--max-height":
            i += 1
            guard i < args.count, let v = Float(args[i]) else { usageError("--max-height requires a number") }
            maxHeight = v
        case "-h", "--help":
            print(usage)
            exit(0)
        default:
            if a.hasPrefix("-") {
                usageError("unknown flag: \(a)")
            } else if masterPath == nil {
                masterPath = a
            } else {
                usageError("unexpected extra argument: \(a)")
            }
        }
        i += 1
    }
}

guard let masterPath else { usageError("missing <master.usdz>") }

if let mn = minHeight, let mx = maxHeight, mn > mx {
    usageError("--min-height (\(mn)) must be <= --max-height (\(mx))")
}

// MARK: - JSON emission (single line, exact key set)

/// Emit the one-line result JSON and exit. `reasons` are the failure causes.
func emitAndExit(pass: Bool, height: Float, anim: String, clipBind: Bool?, reasons: [String]) -> Never {
    func esc(_ s: String) -> String {
        var out = ""
        for ch in s.unicodeScalars {
            switch ch {
            case "\"": out += "\\\""
            case "\\": out += "\\\\"
            case "\n": out += "\\n"
            case "\r": out += "\\r"
            case "\t": out += "\\t"
            default:
                if ch.value < 0x20 {
                    out += String(format: "\\u%04x", ch.value)
                } else {
                    out.unicodeScalars.append(ch)
                }
            }
        }
        return out
    }
    // Finite-guard the height so JSON never contains nan/inf.
    let h = height.isFinite ? height : 0
    let clipStr: String
    switch clipBind {
    case .some(true): clipStr = "true"
    case .some(false): clipStr = "false"
    case .none: clipStr = "null"
    }
    let reasonsStr = reasons.map { "\"\(esc($0))\"" }.joined(separator: ",")
    let json = "{\"pass\":\(pass ? "true" : "false")," +
        "\"height\":\(String(format: "%.4f", h))," +
        "\"anim\":\"\(esc(anim))\"," +
        "\"clip_bind\":\(clipStr)," +
        "\"reasons\":[\(reasonsStr)]}"
    print(json)
    exit(pass ? 0 : 2)
}

// MARK: - Entity helpers

/// The skeletal-animation selection a consuming app should use:
/// the "default subtree animation" (skeletal poses), NOT .first (the non-deforming
/// "global scene animation").
func skeletalAnimation(from entity: Entity) -> AnimationResource? {
    let anims = entity.availableAnimations
    return anims.first { ($0.name ?? "").contains("subtree") } ?? anims.last
}

/// Depth-first: does any descendant (or the entity itself) carry skeletal content?
/// We treat a ModelEntity with a SkeletalPosesComponent, or a mesh whose contents
/// declare skeletal binding, as "has a built skeleton". This mirrors the app's
/// reliance on RealityKit having actually assembled the skin — with no skeleton
/// there is no SkeletalPosesComponent and the mesh is frozen.
func hasSkeletalContent(_ root: Entity) -> Bool {
    var found = false
    func walk(_ e: Entity) {
        if found { return }
        if e.components[SkeletalPosesComponent.self] != nil {
            found = true
            return
        }
        // A ModelEntity whose mesh was authored with skeletal (skinned) parts also
        // signals a built skeleton even before an animation drives it.
        if let model = e as? ModelEntity, let mesh = model.model?.mesh {
            for part in mesh.contents.models.flatMap({ $0.parts }) {
                if part.skeletonID != nil {
                    found = true
                    return
                }
            }
        }
        for c in e.children { walk(c) }
    }
    walk(root)
    return found
}

// MARK: - Main verification (MainActor — RealityKit resources are main-actor)

@MainActor
func run() -> Never {
    var reasons: [String] = []

    // --- Load the master ---
    let masterURL = URL(fileURLWithPath: masterPath)
    let master: Entity
    do {
        master = try Entity.load(contentsOf: masterURL)
    } catch {
        emitAndExit(pass: false, height: 0, anim: "", clipBind: clipPath == nil ? nil : false,
                    reasons: ["master load failed: \(error)"])
    }

    // --- (a) skeleton built (approximated) ---
    let anims = master.availableAnimations
    if anims.isEmpty {
        reasons.append("no availableAnimations on master (skeleton/animation not built)")
    }
    let skeletal = hasSkeletalContent(master)
    if !skeletal {
        reasons.append("no ModelEntity descendant with skeletal content (skeleton not built)")
    }

    // --- (c prerequisite) visual bounds ---
    let vb = master.visualBounds(relativeTo: nil)
    let ext = vb.extents
    let height = ext.y
    let degenerate = !(ext.x.isFinite && ext.y.isFinite && ext.z.isFinite)
        || ext.x <= 0 || ext.y <= 0 || ext.z <= 0
    if degenerate {
        reasons.append(String(format: "degenerate visualBounds extents (%.4f, %.4f, %.4f)", ext.x, ext.y, ext.z))
    }

    // --- (b) the SKELETAL (subtree) animation exists ---
    let masterAnim = skeletalAnimation(from: master)
    let animName = masterAnim?.name ?? ""
    if masterAnim == nil {
        reasons.append("no skeletal (subtree/last) animation on master")
    }

    // --- (c) height window ---
    if let mn = minHeight {
        if !(height >= mn) {
            reasons.append(String(format: "height %.4f below --min-height %.4f", height, mn))
        }
    }
    if let mx = maxHeight {
        if !(height <= mx) {
            reasons.append(String(format: "height %.4f above --max-height %.4f", height, mx))
        }
    }

    // --- (d) cross-file clip bind ---
    var clipBind: Bool? = nil
    if let clipPath {
        clipBind = false
        let clipURL = URL(fileURLWithPath: clipPath)
        do {
            let clipEntity = try Entity.load(contentsOf: clipURL)
            guard let clipAnim = skeletalAnimation(from: clipEntity) else {
                reasons.append("clip has no skeletal (subtree/last) animation")
                emitAndExit(pass: false, height: height, anim: animName, clipBind: false, reasons: reasons)
            }
            // Play the donor clip on the MASTER top-level entity (the app pattern).
            let controller = master.playAnimation(clipAnim.repeat(), transitionDuration: 0.2, startsPaused: false)
            let bound = controller.isValid && controller.duration > 0.5
            clipBind = bound
            if !bound {
                reasons.append(String(format: "clip did not bind on master (isValid=%@ duration=%.4f) — likely 'Cannot find a BindPoint'",
                                      controller.isValid ? "true" : "false", controller.duration))
            }
        } catch {
            reasons.append("clip load failed: \(error)")
            emitAndExit(pass: false, height: height, anim: animName, clipBind: false, reasons: reasons)
        }
    }

    let pass = reasons.isEmpty
    emitAndExit(pass: pass, height: height, anim: animName, clipBind: clipBind, reasons: reasons)
}

// RealityKit resource APIs are @MainActor; hop onto the main actor to run.
Task { @MainActor in run() }
// Keep the process alive until the MainActor task calls exit().
RunLoop.main.run()
