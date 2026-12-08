"""MCP server that lets an LLM spawn and animate avatars in the running VRoxel app.

Thin layer: every tool forwards to the McpBridge component in Unity (see vroxel_bridge.py).
Run with: python Tools/mcp/vroxel_mcp.py   (stdio transport, started by the MCP client)

Installed with VRoxel it is MCP/vroxel-mcp.exe (built by Installer/build_mcp_server.py), and also:
  vroxel-mcp --register claude-desktop     adds VRoxel to Claude Desktop's MCP servers (--unregister removes it)
  vroxel-mcp --print-config                the mcpServers entry for other clients (Cursor, Gemini CLI, ...)
  vroxel-mcp --list-tools                  checks the server starts and lists its tools and examples
"""

from pathlib import Path
from typing import Annotated, Literal, Optional, Union

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resources import TextResource
from pydantic import BaseModel, Field

import vroxel_bridge
import json
import os
import sys


def call(command, **args):
    # Only ToolError messages reach the model; other exceptions arrive as a bare "Error executing tool"
    try:
        return vroxel_bridge.call(command, **args)
    except vroxel_bridge.BridgeError as e:
        raise ToolError(str(e)) from e

mcp = MCPServer(
    "vroxel",
    instructions=(
        "Controls avatars in VRoxel, a VR tool for architectural design. Units are meters, Y is up, "
        "yaw is in degrees clockwise around Y seen from above (0 faces +Z, 90 faces +X). VRoxel must be in Play mode. "
        "Call at most 5 of these tools in parallel, and only for small, quick work such as small block volumes; run large "
        "volumes and other heavy calls one at a time. VRoxel runs them on its main thread, and bigger bursts stall or crash it.\n"
        "Clips: call list_animations first; names follow category_actionName. cycle_motion is how far one clip "
        "cycle moves the avatar in its own frame (right / forward in meters, turn in degrees), for the 181 cm model: "
        "a smaller or taller avatar takes shorter or longer steps, so non-vertical clips move it body_scale times as "
        "far and fast (list_avatars). Vertical clips keep their path, so a stair or ladder fits every avatar, and climb a 3.2 m "
        "storey in whole cycles: 7 stair cycles up or down, or a ladder's start, 2 climbing cycles and top-out. "
        "plan_sequence accounts for both. "
        "get_animation_motion gives the trajectory over time. gesture clips are full-body and standing: playing one "
        "on a sitting avatar stands it up, so seated avatars use the sit_ loops (talking, laughing, clapping) instead.\n"
        "Floors: grounded avatars stand on floors and imported geometry found by raycast and walk through VRoxel "
        "blocks (they sculpt paths). Use get_ground_height to find storeys before placing avatars. Clips marked "
        "vertical (stairs, ladders, steps) move the avatar up or down and make it airborne: it then keeps its height, "
        "e.g. walking on at the top of stairs that don't exist, until its feet reach a real floor again.\n"
        "Sequences: set_sequence scripts multi-step behaviour from an anchor pose. Check it with plan_sequence first. "
        "By default the last step holds; only if the user asks, use end='loop' (repeat) or end='return' (jump back to "
        "the start and wait). For loops, aim for a small loop_gap. restart_sequences replays the scene. A holding last "
        "step keeps its clip playing, so a final walk keeps walking past its target: end such sequences with an idle.\n"
        "Examples: worked recipes with tested numbers are MCP resources vroxel://examples/<name> (conversation, "
        "walk-around, sit-at-desk, stairs, door). Read the matching one before building a scene like it.\n"
        "Colours: every avatar gets a random colour of its own at spawn (list_avatars shows it). Refer to avatars by "
        "colour when talking to the user ('the teal avatar'), and pass the colour as avatar_id when the user names one. "
        "set_avatar_color changes it; no two avatars share a colour.\n"
        "Bodies: spawn_avatar and set_avatar_body take height_cm, weight_kg, sex and muscularity for the shape, and "
        "measurements in cm for proportions (e.g. longer legs), which override the averages; list_avatars shows each "
        "body's current measurements. Chairs and beds keep their height for every body, as stairs and ladders do. "
        "The ends of the scales are extremes (BMI 18 and 35, muscularity 1 for a heavy weightlifter): describe ordinary people "
        "with values in between, and vary them so a group doesn't look alike.\n"
        "Saving: save_animation stores the avatars with their colours, sizes and sequences under a name; "
        "load_animation brings a saved one back (replacing the current avatars unless replace=false) and replays it "
        "from the start. Check list_saved_animations before saving so you don't overwrite the user's work.\n"
        "Desktop camera: in desktop mode, set_desktop_camera frames views and move_desktop_camera flies or orbits the CAD "
        "camera; with record they write the camera recording, which camera_recording plays back and "
        "export_camera_recording renders to frames. Tell the user before taking over their camera.\n"
        "undo / redo only affect changes made through these tools, never the user's own edits."
    ),
)


# Each examples/<name>.md becomes vroxel://examples/<name>; its first line ("# Example: ...") is the title
# and its first paragraph the description
def _register_examples():
    for path in sorted((Path(__file__).parent / "examples").glob("*.md")):
        text = path.read_text(encoding="utf-8")
        title, _, body = text.partition("\n")
        paragraphs = [p for p in body.strip().split("\n\n") if p.strip()]
        description = " ".join(paragraphs[0].split()) if paragraphs else ""
        title = title.lstrip("# ").strip() or path.stem
        mcp.add_resource(TextResource(
            uri=f"vroxel://examples/{path.stem}",
            name=path.stem,
            title=title,
            description=description,
            mime_type="text/markdown",
            text=text,
        ))


_register_examples()


class SequenceStep(BaseModel):
    animation: str = Field(description="Clip name from list_animations")
    duration: Optional[float] = Field(None, ge=0, description="Seconds before the next step; default plays the clip once (or `loops` times)")
    loops: Optional[int] = Field(None, ge=1, description="Repetitions of a looping clip when no duration is given")
    walk_to: Optional[list[float]] = Field(
        None, min_length=3, max_length=3,
        description="[x, y, z] target; the avatar steers there and the step ends on arrival. Needs a clip with speed > 0. "
                    "y is ignored: height comes from the floor, or from the clip for vertical clips",
    )
    face: Optional[float] = Field(None, description="Turn to this yaw (degrees) during the step")
    fade: Optional[float] = Field(None, ge=0, description="Crossfade into this step in seconds")
    speed: Optional[float] = Field(None, ge=0, le=10, description="Playback speed multiplier")
    brush: Optional[Literal["add", "remove", "off"]] = Field(
        None, description="Switch the avatar's block brush when the step begins (as set_avatar_brush, but exactly in "
                          "step, also on replays and in exports); default keeps it")
    brush_size: Optional[float] = Field(None, ge=0.25, le=5, description="Brush size from this step on; default keeps it")


Steps = Annotated[list[SequenceStep], Field(min_length=1, description="Clips to play in order")]
End = Annotated[
    Literal["hold", "loop", "return"],
    Field(description="After the last step: 'hold' keeps its pose (default), 'loop' starts over from the anchor, "
                      "'return' jumps back to the anchor and waits. Use loop / return only when asked"),
]
Start = Annotated[
    Literal["anchor", "current"],
    Field(description="'anchor' replays from the avatar's start pose (spawn pose by default); 'current' starts where it stands now"),
]
# Mirrors AvatarColors.Palette in Unity
Color = Literal["red", "blue", "mint", "canary", "pink", "orange", "green", "purple", "teal", "sand"]
AvatarId = Annotated[str, Field(description="Avatar id (avatar_1) or its colour (teal)")]

# Body: lengths from height (average proportions) or measurements, shape from weight, sex and muscularity
HeightCm = Annotated[Optional[float], Field(ge=50, le=250, description="Body height in cm; sets average proportions. Default: 179 cm for men, 166 cm for women, the model's 181 cm without a sex")]
WeightKg = Annotated[Optional[float], Field(ge=20, le=300, description="Body weight in kg; with the height it gives the BMI that makes the body slimmer or heavier. "
                                                                     "The shapes span BMI 18 (very lean) to 35 (obese); most adults are between 20 and 30")]
Sex = Annotated[Optional[Union[float, Literal["male", "neutral", "female"]]], Field(
    description="'male', 'neutral', 'female', or 0 (male) over 0.5 (neutral) to 1 (female): breast, hips, bottom, shoulders. "
                "Default neutral: the model is gender neutral")]
Muscularity = Annotated[Optional[float], Field(ge=0, le=1, description="0 untrained to 1 a heavy weightlifter or bodybuilder; most people are 0-0.15, regular gym-goers 0.3-0.5, fit athletes 0.5-0.7. "
                                                                         "Muscle counts towards the weight, so it doesn't also read as fat")]
Measurements = Annotated[Optional[dict[str, Optional[float]]], Field(
    description="Real measurements in cm that override the average proportions and stay when height or weight change: "
                "footLength, shoulderHeight, shoulderWidth, elbowSpan, wristSpan, armSpan (fingertip to fingertip), hipHeight, "
                "hipWidth, kneeHeight, ankleHeight, bodyHeight (alone, changes only the head and neck). Legs are hipHeight / kneeHeight / "
                "ankleHeight above the floor; longer legs means raising hipHeight and kneeHeight. list_avatars shows the current "
                "values; null drops one again")]
BodyFile = Annotated[Optional[str], Field(description="A body saved in the character editor (.vrxlbody): a path, or a name in %APPDATA%/VRoxel/Bodies; '' drops it")]

StartPosition = Annotated[Optional[list[float]], Field(min_length=3, max_length=3, description="New anchor [x, y, z]")]
StartYaw = Annotated[Optional[float], Field(description="New anchor yaw in degrees")]


def _sequence_args(steps, end, start, start_position, start_yaw):
    return dict(
        steps=[step.model_dump(exclude_none=True) for step in steps],
        end=end,
        start=start,
        start_position=start_position,
        start_yaw=start_yaw,
    )


@mcp.tool()
def list_animations(
    category: Annotated[Optional[str], Field(description="Only this category, e.g. idle, loco, sit, gesture")] = None,
) -> list:
    """List the clips avatars can play: loop flag, length in seconds, travel speed in m/s, whether it climbs
    (vertical) and cycle_motion."""
    return call("list_animations", category=category)


@mcp.tool()
def get_animation_motion(
    animation: Annotated[str, Field(description="Clip name from list_animations")],
    interval: Annotated[float, Field(ge=0.05, description="Seconds between samples")] = 0.25,
) -> dict:
    """Root motion trajectory of one clip cycle: right / forward / up offset in meters and turn in degrees over time,
    relative to the avatar's pose at clip start. Use it for precise placement, e.g. how far sitting down moves back."""
    return call("get_animation_motion", animation=animation, interval=interval)


@mcp.tool()
def get_ground_height(x: float, z: float) -> dict:
    """Floor heights at (x, z), top to bottom. Several values mean several storeys or overhangs."""
    return call("get_ground_height", x=x, z=z)


@mcp.tool()
def get_assembly_bounds() -> dict:
    """Bounding box of the user's block assembly in world space: min / max / center / size in meters, block count
    and grid spacing. Use it to place avatars in or around the design; get_assembly_groups shows its parts."""
    return call("get_assembly_bounds")


@mcp.tool()
def get_assembly_groups(
    link_distance: Annotated[Optional[float], Field(gt=0, description="Blocks whose centers are at most this far apart (meters) belong to one group. Omit for the building system's default (default_link_distance in the result), which links touching blocks; larger values merge nearby pieces")] = None,
    split_storeys: Annotated[bool, Field(description="Cut each group into storeys at its floor slabs (at least 2 m apart); groups then carry component and storey")] = False,
) -> dict:
    """The user's block assembly as groups of connected blocks, largest first: per group its block count, center
    (mean of the block centers), min / max bounds in meters, fill (share of the bounding box filled with blocks, 0-1:
    low for shells, frames and scattered blocks) and, for building systems with several part types, blocks per type.
    A connected building is one group unless split_storeys is set. Over 100 groups the result holds only the 10
    largest and a path to a JSON file with all of them: process that file with a script rather than reading it."""
    return call("get_assembly_groups", link_distance=link_distance, split_storeys=split_storeys)


@mcp.tool()
def spawn_avatar(
    position: Annotated[list[float], Field(description="[x, y, z] in meters; snaps to a floor within 0.5 m above or 1.5 m below y", min_length=3, max_length=3)],
    yaw: Annotated[float, Field(description="Facing direction in degrees around Y")] = 0,
    on_floor: Annotated[bool, Field(description="False places the avatar exactly at y, airborne, e.g. on a floor that doesn't exist")] = True,
    height_cm: HeightCm = None,
    weight_kg: WeightKg = None,
    sex: Sex = None,
    muscularity: Muscularity = None,
    measurements: Measurements = None,
    body_file: BodyFile = None,
    color: Annotated[Optional[Color], Field(description="Colour no other avatar has; default is a random free one")] = None,
    animation: Annotated[Optional[str], Field(description="Clip to start immediately")] = None,
    name: Annotated[Optional[str], Field(description="Display name in the scene")] = None,
) -> dict:
    """Spawn an avatar and return its id and colour; the other tools address it by either. Its spawn pose is its anchor."""
    return call(
        "spawn_avatar",
        position=position,
        yaw=yaw,
        on_floor=on_floor,
        height_cm=height_cm,
        weight_kg=weight_kg,
        sex=sex,
        muscularity=muscularity,
        measurements=measurements,
        body_file=body_file,
        color=color,
        animation=animation,
        name=name,
    )


@mcp.tool()
def play_animation(
    avatar_id: AvatarId,
    animation: Annotated[str, Field(description="Clip name from list_animations")],
    fade: Annotated[Optional[float], Field(description="Crossfade in seconds", ge=0)] = None,
    speed: Annotated[Optional[float], Field(description="Playback speed multiplier", ge=0, le=10)] = None,
) -> dict:
    """Crossfade an avatar into a single clip from where it stands now, replacing its sequence and anchor.
    One-shot clips hold their last frame when they end."""
    return call("play_animation", avatar_id=avatar_id, animation=animation, fade=fade, speed=speed)


@mcp.tool()
def plan_sequence(
    steps: Steps,
    avatar_id: Annotated[Optional[str], Field(description="Plan from this avatar's anchor or current pose (id or colour)")] = None,
    end: End = "hold",
    start: Start = "anchor",
    start_position: StartPosition = None,
    start_yaw: StartYaw = None,
) -> dict:
    """Dry run of set_sequence: start / end time, position, yaw and grounded state of every step, plus loop_gap
    (distance from the last step's end back to the anchor). Changes nothing. The sequence is replayed frame by frame
    like VRoxel plays it (crossfades, steering, floors), so the plan matches what the avatar will do."""
    return call("plan_sequence", avatar_id=avatar_id, **_sequence_args(steps, end, start, start_position, start_yaw))


@mcp.tool()
def set_sequence(
    avatar_id: AvatarId,
    steps: Steps,
    end: End = "hold",
    start: Start = "anchor",
    start_position: StartPosition = None,
    start_yaw: StartYaw = None,
) -> dict:
    """Give an avatar a scripted sequence, e.g. walk to a door, open it, then idle, and return its plan."""
    return call("set_sequence", avatar_id=avatar_id, **_sequence_args(steps, end, start, start_position, start_yaw))


@mcp.tool()
def restart_sequences(
    avatar_id: Annotated[Optional[str], Field(description="Only this avatar (id or colour); default restarts all, in sync")] = None,
) -> list:
    """Replay sequences from their anchors, e.g. to review a scene from the beginning."""
    return call("restart_sequences", avatar_id=avatar_id)


@mcp.tool()
def list_avatars() -> list:
    """List the avatars spawned through this server, with colour, position, facing, current clip and sequence."""
    return call("list_avatars")


@mcp.tool()
def remove_avatar(avatar_id: AvatarId) -> dict:
    """Delete an avatar from the scene."""
    return call("remove_avatar", avatar_id=avatar_id)


@mcp.tool()
def set_avatar_color(
    avatar_id: AvatarId,
    color: Annotated[Color, Field(description="New colour; must not be worn by another avatar")],
) -> dict:
    """Change an avatar's colour, e.g. when the user wants to tell avatars apart differently."""
    return call("set_avatar_color", avatar_id=avatar_id, color=color)


@mcp.tool()
def set_avatar_brush(
    avatar_id: AvatarId,
    mode: Annotated[Optional[Literal["add", "remove", "off"]], Field(description="'add' fills blocks wherever its body moves, 'remove' carves them away, 'off' stops; default keeps the current mode")] = None,
    size: Annotated[Optional[float], Field(ge=0.25, le=5, description="Thickness of the brush relative to the body (1); 2 adds or removes a swath twice as thick, e.g. a wider path. Default keeps the current size")] = None,
) -> dict:
    """Let an avatar's body add or remove VRoxel blocks wherever it moves, e.g. carve a path or a seat by walking or
    sitting through blocks. The blocks are the user's design edits: they go on the user's undo, while undo here only
    switches the brush back. While any avatar brushes, animation advances at most 1/30 s per frame, so if brushing
    lowers the frame rate, all avatars slow down rather than leave gaps in the stroke."""
    return call("set_avatar_brush", avatar_id=avatar_id, mode=mode, size=size)


Point = Annotated[Optional[list[float]], Field(min_length=3, max_length=3, description="Box, sphere or cylinder center [x, y, z]")]


@mcp.tool()
def create_block_volume(
    shape: Annotated[Literal["box", "sphere", "cylinder", "capsule"], Field(description="box: center + size (axis aligned); sphere: center + radius; cylinder: center + radius + height (vertical); capsule: axis_start + axis_end + radius")],
    mode: Annotated[Literal["add", "remove"], Field(description="'add' fills the volume with building blocks, 'remove' empties it")] = "add",
    center: Point = None,
    size: Annotated[Optional[list[float]], Field(min_length=3, max_length=3, description="Box size [x, y, z] in meters")] = None,
    radius: Annotated[Optional[float], Field(gt=0, description="Radius in meters")] = None,
    height: Annotated[Optional[float], Field(gt=0, description="Cylinder height in meters")] = None,
    axis_start: Annotated[Optional[list[float]], Field(min_length=3, max_length=3, description="Capsule axis start [x, y, z]")] = None,
    axis_end: Annotated[Optional[list[float]], Field(min_length=3, max_length=3, description="Capsule axis end [x, y, z]")] = None,
    estimate_only: Annotated[bool, Field(description="Only count the blocks the volume would hold")] = False,
    confirm: Annotated[bool, Field(description="Set only after the user explicitly agreed to a volume over 200,000 blocks")] = False,
) -> dict:
    """Add or remove a volume of building blocks on the active bond's grid; the blocks are the user's design edits and
    go on the user's undo (one step per volume). The block count is estimated first: over 200,000 blocks nothing is
    generated and the result says needs_confirmation, so ask the user, and over 1,000,000 also advise against it
    (VRoxel gets slow); call again with confirm=true only if the user agrees. get_assembly_bounds shows the design.
    For more than a couple of volumes use create_block_volumes."""
    return call("create_block_volume", shape=shape, mode=mode, center=center, size=size, radius=radius, height=height,
                axis_start=axis_start, axis_end=axis_end, estimate_only=estimate_only, confirm=confirm)


class BlockVolume(BaseModel):
    shape: Annotated[Literal["box", "sphere", "cylinder", "capsule"], Field(description="box: center + size (axis aligned); sphere: center + radius; cylinder: center + radius + height (vertical); capsule: axis_start + axis_end + radius")]
    center: Point = None
    size: Annotated[Optional[list[float]], Field(min_length=3, max_length=3, description="Box size [x, y, z] in meters")] = None
    radius: Annotated[Optional[float], Field(gt=0, description="Radius in meters")] = None
    height: Annotated[Optional[float], Field(gt=0, description="Cylinder height in meters")] = None
    axis_start: Annotated[Optional[list[float]], Field(min_length=3, max_length=3, description="Capsule axis start [x, y, z]")] = None
    axis_end: Annotated[Optional[list[float]], Field(min_length=3, max_length=3, description="Capsule axis end [x, y, z]")] = None


@mcp.tool()
def create_block_volumes(
    volumes: Annotated[list[BlockVolume], Field(min_length=1, max_length=1000, description="The volumes, up to 1000")],
    mode: Annotated[Literal["add", "remove"], Field(description="'add' fills every volume with building blocks, 'remove' empties them")] = "add",
    estimate_only: Annotated[bool, Field(description="Only count the blocks the volumes would hold")] = False,
    confirm: Annotated[bool, Field(description="Set only after the user explicitly agreed to over 200,000 blocks in total")] = False,
) -> dict:
    """Add or remove many volumes of building blocks in one call, e.g. to clear dozens of leftover blocks (a sphere of
    about 0.09 m radius around a block's center takes exactly that block). VRoxel runs 5 volumes per frame and answers
    when all are done, with the blocks each volume changed (changed_per_volume, in order) so you can check them. One
    undo step for the whole call. The total block estimate needs the user's confirmation as in create_block_volume."""
    return call("create_block_volumes", volumes=[v.model_dump(exclude_none=True) for v in volumes], mode=mode,
                estimate_only=estimate_only, confirm=confirm)


@mcp.tool()
def set_avatar_body(
    avatar_id: AvatarId,
    height_cm: HeightCm = None,
    weight_kg: WeightKg = None,
    sex: Sex = None,
    muscularity: Muscularity = None,
    measurements: Measurements = None,
    body_file: BodyFile = None,
) -> dict:
    """Change an avatar's body: height, weight, sex, muscularity or single measurements. Values left out keep their
    current setting. Its sequence plays on; steps of non-vertical clips scale with the new leg length."""
    return call("set_avatar_body", avatar_id=avatar_id, height_cm=height_cm, weight_kg=weight_kg, sex=sex,
                muscularity=muscularity, measurements=measurements, body_file=body_file)


AnimationName = Annotated[str, Field(description="1-64 letters, digits, spaces, '-' or '_'", min_length=1, max_length=64)]


@mcp.tool()
def save_animation(
    name: AnimationName,
    description: Annotated[Optional[str], Field(description="What happens in it, shown by list_saved_animations")] = None,
    avatars: Annotated[Optional[list[str]], Field(description="Avatar ids or colours to save; default all")] = None,
    overwrite: Annotated[bool, Field(description="Replace a saved animation with the same name")] = False,
) -> dict:
    """Save the avatars (colour, body size, anchor) and their sequences as a named animation in VRoxel's
    AppData folder. Clips are stored by name."""
    return call("save_animation", name=name, description=description, avatars=avatars, overwrite=overwrite)


@mcp.tool()
def list_saved_animations() -> list:
    """Saved animations with description, save time and their avatars (name, colour, number of steps)."""
    return call("list_saved_animations")


@mcp.tool()
def load_animation(
    name: AnimationName,
    replace: Annotated[bool, Field(description="Remove the current avatars first (default); false adds the saved ones")] = True,
) -> dict:
    """Spawn a saved animation's avatars and replay their sequences from the start, in sync. One undo reverts the
    whole load. Warnings list clips missing from the library and colours that had to change."""
    return call("load_animation", name=name, replace=replace)


@mcp.tool()
def set_microphone(
    microphone: Annotated[Optional[str], Field(description="The microphone's name or a unique part of it, or 'default' for the system's default; leave out to only list them")] = None,
) -> dict:
    """List the microphones and the one VRoxel's speech input (push to talk, transcribed by Whisper) records from, or
    switch to another. The choice is kept for later sessions and takes effect from the next recording. Needs speech to
    text to be installed."""
    return call("set_microphone", microphone=microphone)


@mcp.tool()
def get_player_pose() -> dict:
    """Where the VR player is: feet on the floor, heading (the way they look), head position and pitch, and both
    controllers' positions and headings (null if not tracked), with the world scale. Only in VR mode."""
    return call("get_player_pose")


@mcp.tool()
def teleport_player(
    position: Annotated[list[float], Field(min_length=3, max_length=3, description="Where the player's feet go [x, y, z]; y is the floor (get_ground_height)")],
    yaw: Annotated[Optional[float], Field(description="Heading to face in degrees; default keeps the current one")] = None,
) -> dict:
    """Move the VR player, e.g. to an avatar's starting point before it carves, so the user sees it from there. Lowers
    VRoxel's elevation platform, as a teleport does. Only in VR mode; tell the user before moving them."""
    return call("teleport_player", position=position, yaw=yaw)


Vec3 = Annotated[Optional[list[float]], Field(min_length=3, max_length=3)]
CamPosition = Annotated[Vec3, Field(description="Camera position [x, y, z]")]
LookAt = Annotated[Vec3, Field(description="Point to look at [x, y, z]; it becomes the orbit pivot for the mouse")]
CamYaw = Annotated[Optional[float], Field(description="View heading in degrees (0 faces +Z, 90 faces +X)")]
CamPitch = Annotated[Optional[float], Field(ge=-80, le=80, description="View pitch in degrees, negative looks down")]
CamDistance = Annotated[Optional[float], Field(gt=0, description="Distance between camera and the point looked at, in meters")]
RecordMode = Annotated[
    Literal["off", "new", "append"],
    Field(description="Write the move into the camera recording, one pose per video frame: 'new' replaces the recorded "
                      "path, 'append' adds to it (to chain moves into one take), 'off' just moves the camera"),
]


class CameraKeyframe(BaseModel):
    duration: float = Field(ge=0.1, description="Seconds to get here from the previous keyframe (or the start view)")
    position: CamPosition = None
    look_at: LookAt = None
    yaw: CamYaw = None
    pitch: CamPitch = None
    distance: CamDistance = None


class CameraOrbit(BaseModel):
    degrees: float = Field(description="How far to circle; positive is clockwise seen from above, 360 a full turn")
    duration: float = Field(ge=0.1, le=600, description="Seconds for the orbit")
    center: Vec3 = Field(None, description="Point circled and looked at; default the current look-at point")
    radius: Optional[float] = Field(None, gt=0, description="Horizontal distance from the center; default the current one")
    height: Optional[float] = Field(None, description="Camera height above the center (negative below); default the current one")
    start_angle: Optional[float] = Field(None, description="Bearing from the center to the camera at the start, as a yaw; default where the camera is now")


@mcp.tool()
def get_desktop_camera() -> dict:
    """The desktop (CAD) camera: its view (position, look_at point it orbits around, yaw, pitch, distance), field of
    view, a running scripted move, and the camera recording (live recording, playback, recorded seconds, whether it is
    long enough to play, smoothing, export progress). Only in desktop mode, not VR."""
    return call("get_desktop_camera")


@mcp.tool()
def set_desktop_camera(
    position: CamPosition = None,
    look_at: LookAt = None,
    yaw: CamYaw = None,
    pitch: CamPitch = None,
    distance: CamDistance = None,
    field_of_view: Annotated[Optional[float], Field(ge=5, le=120, description="Vertical field of view in degrees (not recorded)")] = None,
) -> dict:
    """Place the desktop (CAD) camera at once. With a position it looks at look_at, else along yaw / pitch, else keeps
    looking at the same point. Without a position it orbits: it looks at look_at (default the current point) along
    yaw / pitch from distance away, e.g. look_at the design's center, yaw 225, pitch -30, distance 40 views it from the
    north-east, from above. Omitted values keep the current view; get_assembly_bounds gives the design's center and
    size. The user's mouse orbits, pans and zooms on from the new view. Stops a scripted move or a playback."""
    return call("set_desktop_camera", position=position, look_at=look_at, yaw=yaw, pitch=pitch, distance=distance,
                field_of_view=field_of_view)


@mcp.tool()
def move_desktop_camera(
    keyframes: Annotated[Optional[list[CameraKeyframe]], Field(description="Views to fly through, each like set_desktop_camera and relative to the one before; the move starts from the current view")] = None,
    orbit: Annotated[Optional[CameraOrbit], Field(description="Circle a point instead, looking at it")] = None,
    easing: Annotated[Literal["smooth", "linear"], Field(description="'smooth' starts and ends at rest, 'linear' moves evenly (for chaining moves or looping orbits)")] = "smooth",
    record: RecordMode = "off",
    queue: Annotated[bool, Field(description="Play after the running and queued moves (starting where they end) instead of replacing them")] = False,
) -> dict:
    """Fly the desktop (CAD) camera smoothly through keyframes on a spline, or orbit a point, in the background; give
    keyframes or orbit. The camera turns smoothly, also on the spot, and keeps a point in view while consecutive
    keyframes look at it. With record, the move goes into the camera recording exactly at its frame rate, so it plays
    back (camera_recording play, or P) and exports to frames (export_camera_recording) like a path recorded with the
    mouse; playback needs at least 100 poses (3.4 s at 30 fps). Moves from queue=true calls play one after the other;
    with record='append' they make one take. Returns the resolved keyframes and the duration; get_desktop_camera shows
    the progress, stop_desktop_camera ends it."""
    return call(
        "move_desktop_camera",
        keyframes=[k.model_dump(exclude_none=True) for k in keyframes] if keyframes else None,
        orbit=orbit.model_dump(exclude_none=True) if orbit else None,
        easing=easing, record=record, queue=queue,
    )


@mcp.tool()
def stop_desktop_camera() -> dict:
    """Stop the scripted camera move where it is and drop the queued ones; a recording keeps what played of the move."""
    return call("stop_desktop_camera")


@mcp.tool()
def camera_recording(
    action: Annotated[Optional[Literal["status", "play", "stop", "record", "clear"]], Field(
        description="'play' plays the recorded path from the start in a loop (as P), 'stop' stops playback or live "
                    "recording, 'record' records the user's own mouse moves (as R; it continues the path unless the "
                    "camera jumped), 'clear' empties the path, 'status' only reports")] = "status",
    sampling_width: Annotated[Optional[float], Field(ge=1, le=1000, description="Playback and export smooth the path "
                    "over this many poses (the record menu's slider, not updated here): 1 plays scripted moves exactly, "
                    "larger values steady hand-made mouse paths")] = None,
) -> dict:
    """Control the desktop camera's recorder, which records a camera path and plays it back for review or export.
    Returns its state."""
    return call("camera_recording", action=action, sampling_width=sampling_width)


@mcp.tool()
def export_camera_recording(
    kind: Annotated[Literal["video", "screenshot"], Field(description="'video' renders the recorded path to numbered PNG frames; 'screenshot' saves the current view as a 3840x2160 JPG")] = "video",
    name: Annotated[Optional[str], Field(description="File name (letters, digits, spaces, - and _) in %APPDATA%/VRoxel/Recordings; video frames go into a folder of that name. Default: a timestamp")] = None,
    path: Annotated[Optional[str], Field(description="Full path instead of a name: a .png name for the frames (name_00000.png, ...) or a .jpg file")] = None,
    overwrite: Annotated[bool, Field(description="Replace an existing screenshot or the frames of an earlier export with that name")] = False,
    restart_sequences: Annotated[bool, Field(description="Video: restart all avatar sequences in the export's first frame, so a scene timed to the camera path (e.g. one orbit per loop) starts with it")] = False,
) -> dict:
    """Export from the desktop camera as the record menu does, with VRoxel's interface hidden. A video plays the
    recorded path once and writes one frame per pose, smoothed with the current sampling width; it runs in the
    background and get_desktop_camera shows its progress. Join the frames into a video with ffmpeg at the frame rate
    given. During a video export animation advances exactly one frame per image (1 / frame_rate), so avatars, their
    brushes and the camera path stay in step whatever the rendering speed."""
    return call("export_camera_recording", kind=kind, name=name, path=path, overwrite=overwrite,
                restart_sequences=restart_sequences)


@mcp.tool()
def save_scene(
    name: Annotated[Optional[str], Field(description="Saves to VRoxel's Scenes folder under this name (letters, digits, spaces, - and _)")] = None,
    path: Annotated[Optional[str], Field(description="A .vrxl file to save to instead of a name")] = None,
    overwrite: Annotated[bool, Field(description="Replace an existing file")] = False,
    include_inactive: Annotated[bool, Field(description="Also save blocks turned into point clouds (default, as the Esc menu's Save all)")] = True,
) -> dict:
    """Save the VRoxel design (the blocks) as a .vrxl file, as the Esc menu's Save does; avatars aren't part of it.
    To keep a scene's avatars too, also call save_animation, ideally with the same name."""
    return call("save_scene", name=name, path=path, overwrite=overwrite, include_inactive=include_inactive)


@mcp.tool()
def list_saved_scenes() -> list:
    """Scenes saved in VRoxel's Scenes folder (by save_scene), with save time and size."""
    return call("list_saved_scenes")


@mcp.tool()
def load_scene(
    name: Annotated[Optional[str], Field(description="A scene in VRoxel's Scenes folder (list_saved_scenes)")] = None,
    path: Annotated[Optional[str], Field(description="A .vrxl (or exported .json) file to load instead of a name")] = None,
    replace: Annotated[bool, Field(description="Clear the current design first (default); false adds the file's blocks to it")] = True,
    as_point_cloud: Annotated[bool, Field(description="Load the blocks as an inactive point cloud, as a reference")] = False,
) -> dict:
    """Load a saved VRoxel design (blocks), as the Esc menu's Load does. Replacing clears the user's current design
    and their undo history, so ask before replacing unsaved work. A file of another building system switches VRoxel to
    it, but only while the design has under 1000 blocks. It loads in the background: check with get_assembly_bounds.
    To bring back the scene's avatars too, also call load_animation with the same name."""
    return call("load_scene", name=name, path=path, replace=replace, as_point_cloud=as_point_cloud)


@mcp.tool()
def quit_program() -> dict:
    """End Play mode in the Unity editor, or close VRoxel, cleanly: the bridge, speech to text and its server stop, the
    assistant terminal stays open. Unsaved work is lost, so save first (save_scene, save_animation) and only quit
    when the user asks; afterwards these tools can't reach VRoxel until it runs again."""
    return call("quit_program")


@mcp.tool()
def undo() -> dict:
    """Undo the last spawn, removal, sequence or colour change, or animation load, made through these tools."""
    return call("undo")


@mcp.tool()
def redo() -> dict:
    """Redo the last undone change."""
    return call("redo")


def server_command():
    """How an MCP client starts this server: the installed exe, or Python with this script during development."""
    if getattr(sys, "frozen", False):
        return {"command": sys.executable}
    return {"command": sys.executable, "args": [str(Path(__file__).resolve())]}


def claude_desktop_configs():
    """Claude Desktop's config files: the regular install, and the Microsoft Store one, which keeps its own copy."""
    paths = [Path(os.environ.get("APPDATA", "")) / "Claude" / "claude_desktop_config.json"]
    packages = Path(os.environ.get("LOCALAPPDATA", "")) / "Packages"
    if packages.is_dir():
        paths += [package / "LocalCache" / "Roaming" / "Claude" / "claude_desktop_config.json"
                  for package in packages.glob("*Claude*")]
    return paths


def register_claude_desktop(add):
    """Adds or removes the vroxel entry in Claude Desktop's mcpServers, keeping everything else in the file. Every
    existing config is updated; without one, registering creates the regular one."""
    paths = claude_desktop_configs()
    existing = [path for path in paths if path.exists()]
    for path in existing or (paths[:1] if add else []):
        config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        servers = config.setdefault("mcpServers", {})
        if add:
            servers["vroxel"] = server_command()
        elif "vroxel" in servers:
            del servers["vroxel"]
        else:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        print(("Registered in " if add else "Removed from ") + str(path) + ". Restart Claude Desktop to apply it.")


if __name__ == "__main__":
    if "--register" in sys.argv or "--unregister" in sys.argv:
        register_claude_desktop("--register" in sys.argv)
    elif "--print-config" in sys.argv:
        print(json.dumps({"mcpServers": {"vroxel": server_command()}}, indent=2))
    elif "--list-tools" in sys.argv:
        import asyncio
        tools = asyncio.run(mcp.list_tools())
        resources = asyncio.run(mcp.list_resources())
        print(len(tools), "tools:", ", ".join(tool.name for tool in tools))
        print(len(resources), "examples:", ", ".join(str(resource.uri) for resource in resources))
    else:
        mcp.run()
