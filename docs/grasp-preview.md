# Grasp preview

The shared robot tools include `grasp_preview`, a read-only overlay of a proposed parallel-jaw grasp.
The image path selects the camera intrinsics, extrinsics and measured depth from its original snapshot.

## Use

1. In a `robot_agent` node, call `read_observation(body)` and choose a camera with depth.
2. Obtain a target point with `locate_pixels(body, image, pixels)`, and build the proposed grasp pose in the body's frame.
3. Call `grasp_preview` on the same image before acting. Example arguments (illustrative pose, not an instruction to move):

```json
{
  "body": "left",
  "image": "robot/left/obs/1/head.jpg",
  "pose": [0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 0.0],
  "jaw_width": 0.08,
  "finger_length": 0.06,
  "tolerance": 0.01
}
```

The centre is between the fingers. The w-first quaternion orients x through the fingers, y along the jaws'
opening direction, and z along x × y. At least one quaternion component must have magnitude at least
`1e-12`. The tool defaults for jaw width, finger length and tolerance are `0.08`, `0.06` and `0.01` m.

Cyan denotes a point at the measured surface, within tolerance or closer to the camera. Orange denotes a
point behind the surface by more than the tolerance. Gray represents unmeasured or invalid depth. The
approach arrow points along +x. The palm and finger outlines show the jaw opening and the short reference
line at the arrow tip follows +z where projected.

The tool returns `camera`, `preview_image`, `center`, `segments` and `legend`. The `center` contains `pixel`
(source-image coordinates), `camera_depth`, `observed_depth`, `depth_delta` (target minus observed, in metres)
and `visibility`. An `out_of_view` centre has a null pixel and no observed depth. Each segment identifies the
gripper part, two source-image endpoints and the depth classification. `ToolResult.images` presents a new
PNG written to `images/<node_id>/` by `image_process`.

## Implementation

`RobotClient` shares lookup and depth loading with `locate_pixels`. For a local gripper point, the geometry module
applies `inv(T_body_camera) @ T_body_gripper`, then projects with the camera intrinsic matrix. Edges are clipped
to positive optical depth and the image bounds. The module samples each clipped line in pixel space, computes
optical z using inverse-depth interpolation, and merges consecutive spans of equal depth classification.
The shared library wrapper adapts those spans to annotations on the unchanged source image.
`locate_pixels` uses the inverse of the full intrinsic matrix, so a measured point reprojects to its source
pixel even with a nonzero calibration skew.

## Verification

Run from the repository root with the project environment active:

```bash
python -m unittest discover -s tests -p 'test_grasp_preview*.py' -v
```

The geometry tests cover camera and target transforms, gripper dimensions, colour boundaries, invalid depth,
and viewport and near-plane clipping. The integration tests publish synthetic snapshots under the existing
protocol and use the `RobotAgent` toolset to invoke the tool. They verify historical depth and calibration,
`locate_pixels`, projection/back-projection with calibration skew, invalid inputs, safe paths, a decodable PNG,
and byte-identical RGB and action files.

The feedback workflow test runs the real `RobotAgent.run` loop with a scripted model and a CPU-generated
RGB-D scene (a table and two cuboids rendered by ray-box intersection). The first target is behind the
measured object surface. The scripted model reads the actual preview response, calls `locate_pixels`, and
uses that result to revise its target before requesting another preview and calling `finish`. It asserts the
source pixel round trip, depth classification, returned image paths and byte-identical source RGB, depth,
and action files. No movement is issued. The scripted policy tests feedback delivery and correction wiring,
not an LLM’s independent visual reasoning or a successful physical grasp.

To retain the complete fixture, both actual preview PNGs, and the JSON trajectory, choose a new output folder
outside the repository and run (with the core package installed):

```bash
python tests/test_grasp_preview_workflow.py --output /path/to/new/grasp-preview-workflow
```

The scene is procedural synthetic RGB-D, not a RoboDojo screenshot or a real-camera recording.

## Independent CPU verification record

The feature commit `eefbde04007a84e4c753e2f3e3fed0c2ec5b3f0c` was verified in a clean Ubuntu runner on
Python 3.11.18, NumPy 2.4.6, Pillow 13.0.0 and Pydantic 2.14.4 on 2026-12-03. The fork-side verification
commit `addbc5397f93895be5d9b4df74eb1284714397fc` adds only the CI workflow.

- `python -W error -m unittest discover -s tests -v`: 30/30 tests passed (19 geometry, 10 integration,
  one feedback-workflow test).
- The scripted feedback demonstration retained the source pixel [240, 152], corrected optical target
  depth from 1.00 m to the observed 0.82 m, and changed depth ordering from occluded to visible.
  The depth residual went from +0.18 m to 0 m; RGB, depth and action files remained byte-identical.
- [Completed CI run](https://github.com/WonderfulClaire/EMERGE-Policy2.0/actions/runs/47056632281)
- [Archived test log and JSON trajectory](https://github.com/WonderfulClaire/EMERGE-Policy2.0/tree/evidence/grasp-preview/evidence/grasp-preview)
- [Original CI artifact with preview PNGs and fixture](https://github.com/WonderfulClaire/EMERGE-Policy2.0/actions/runs/47056632281/artifacts/15695202379)

The verification used a procedural synthetic scene, with no physical robot and no RoboDojo/Isaac Sim
execution. This documentation-only update does not modify the tested implementation.

## Design boundaries

The overlay uses schematic line geometry and nearest-pixel depth. Occlusion depends on the chosen camera,
and unknown depth gives no evidence about free space. Continue to use the original action workflow and its
approval rules for movement, with reachability and collision reasoning outside the preview.
