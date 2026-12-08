using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEngine;

// MCP commands that add or remove volumes of building blocks on the active bond's grid. The block count is estimated
// from the volume first; large volumes need the user's confirmation, as GPU instancing and undo get slow with millions.
// Like the VR spawner, the blocks are the user's design edits and go on the user's UndoStack: one entry per
// create_block_volume, one per create_block_volumes call, whose volumes run a few per frame.
public static class BlockCommands
{
    // Above this the LLM must ask the user before generating; above the second it also advises against it
    const int ConfirmBlocks = 200000;
    const int DiscourageBlocks = 1000000;

    // create_block_volumes runs this many volumes per frame, and takes at most MaxVolumes in one call
    const int VolumesPerFrame = 5;
    const int MaxVolumes = 1000;

    public static void Register(McpBridge bridge)
    {
        bridge.Register("create_block_volume", CreateBlockVolume);
        bridge.Register("create_block_volumes", CreateBlockVolumes);
    }

    // Many volumes in one call, all added or all removed, VolumesPerFrame of them per frame so VRoxel keeps running
    // smoothly. Answers when all are done, with the blocks each volume changed; one undo step for the whole call.
    static object CreateBlockVolumes(JObject args)
    {
        Bond bond = GameManager.Bond;
        if (BlockContainer.Container == null || bond == null)
            throw new McpException("No block assembly in this scene");

        string mode = Mode(args);
        JArray list = args["volumes"] as JArray;
        if (list == null || list.Count == 0)
            throw new McpException("volumes must be a list of volumes, each with shape and its sizes");
        if (list.Count > MaxVolumes)
            throw new McpException("At most " + MaxVolumes + " volumes per call; split the list");

        int count = list.Count;
        Bond.BrushShape[] shapes = new Bond.BrushShape[count];
        float volume = 0;
        for (int i = 0; i < count; ++i)
        {
            JObject entry = list[i] as JObject;
            if (entry == null)
                throw new McpException("volumes[" + i + "] must be an object with shape and its sizes");
            try
            {
                string shape = ((string)entry["shape"] ?? "").Trim().ToLowerInvariant();
                volume += Volume(shape, entry);
                shapes[i] = Shape(shape, entry);
            }
            catch (McpException e)
            {
                throw new McpException("volumes[" + i + "]: " + e.Message);
            }
        }

        int estimate = Mathf.RoundToInt(volume * bond.BlocksPerCubicMeter);
        object estimateOnly = EstimateOnly(args, estimate, volume);
        if (estimateOnly != null)
            return estimateOnly;

        bool add = mode == "add";
        int[] changed = new int[count];
        int next = 0;
        int frames = 0;

        return new McpDeferred(
            () =>
            {
                ++frames;
                for (int k = 0; k < VolumesPerFrame && next < count; ++k, ++next)
                    changed[next] = Apply(bond, shapes[next], add);
                return next < count;
            },
            () =>
            {
                if (BlockContainer.Container != null)
                    BlockContainer.Container.FinishStroke(add ? PlacementModeType.Spawn : PlacementModeType.Destroy);
                int total = changed.Sum();
                MessageSystem.DisplayMessage((add ? "Added " : "Removed ") + total.ToString("N0") + " blocks in " + next + " volumes");

                return new
                {
                    done = next == count,
                    mode = mode,
                    changed = total,
                    // Blocks each volume changed, in the order given; a volume overlapping an earlier one finds fewer
                    changed_per_volume = changed,
                    volumes_done = next,
                    estimated_blocks = estimate,
                    frames = frames
                };
            });
    }

    static string Mode(JObject args)
    {
        string mode = ((string)args["mode"] ?? "add").Trim().ToLowerInvariant();
        if (mode != "add" && mode != "remove")
            throw new McpException("mode must be 'add' or 'remove'");
        return mode;
    }

    // The estimate instead of the edit, when asked for or when the edit needs the user's confirmation; else null
    static object EstimateOnly(JObject args, int estimate, float volume)
    {
        bool confirmed = (bool?)args["confirm"] ?? false;
        bool estimateOnly = (bool?)args["estimate_only"] ?? false;
        if (!estimateOnly && (estimate <= ConfirmBlocks || confirmed))
            return null;

        return new
        {
            done = false,
            estimated_blocks = estimate,
            volume_m3 = AvatarCommands.Round(volume),
            needs_confirmation = estimate > ConfirmBlocks,
            advice = estimate > DiscourageBlocks
                ? "Over a million blocks: VRoxel may become slow, and saving, loading and undo take long. Advise the user " +
                  "against it and suggest a smaller volume or a coarser bond; only with their explicit go-ahead call again with confirm=true."
                : estimate > ConfirmBlocks
                    ? "Over 200,000 blocks: ask the user whether to go ahead, and call again with confirm=true only if they agree."
                    : null
        };
    }

    // Adds the volume's free cells or removes its placed blocks, into the current stroke; the blocks changed
    static int Apply(Bond bond, Bond.BrushShape shape, bool add)
    {
        BlockContainer container = BlockContainer.Container;
        if (container == null)
            throw new McpException("The block assembly is gone");

        PositionKey[][] keys;
        System.Collections.Generic.Dictionary<PositionKey, PositionEntry> placed = container.BlockDictionary;
        Matrix4x4[][] blocks = bond.GetBlocksInShapes(new[] { shape },
            add ? (key => !placed.ContainsKey(key)) : (System.Func<PositionKey, bool>)(key => placed.ContainsKey(key)), out keys);

        bool[][] mask = add ? container.AddBlocks(blocks, keys) : container.RemoveBlocks(blocks, keys).blockMask;
        return mask.Sum(part => part.Count(changed => changed));
    }

    static object CreateBlockVolume(JObject args)
    {
        Bond bond = GameManager.Bond;
        if (BlockContainer.Container == null || bond == null)
            throw new McpException("No block assembly in this scene");

        string shape = ((string)args["shape"] ?? "").Trim().ToLowerInvariant();
        string mode = Mode(args);

        float volume = Volume(shape, args);
        int estimate = Mathf.RoundToInt(volume * bond.BlocksPerCubicMeter);
        object estimateOnly = EstimateOnly(args, estimate, volume);
        if (estimateOnly != null)
            return estimateOnly;

        // Only the blocks that change: free cells when adding, placed blocks when removing
        bool add = mode == "add";
        int changed = Apply(bond, Shape(shape, args), add);
        BlockContainer.Container.FinishStroke(add ? PlacementModeType.Spawn : PlacementModeType.Destroy);

        MessageSystem.DisplayMessage((mode == "add" ? "Added " : "Removed ") + changed.ToString("N0") + " blocks");

        return new
        {
            done = true,
            mode = mode,
            // How many blocks were added (free cells of the volume) or removed (placed ones)
            changed = changed,
            estimated_blocks = estimate
        };
    }

    static float Volume(string shape, JObject args)
    {
        switch (shape)
        {
            case "box":
                Vector3 size = Size(args);
                return size.x * size.y * size.z;
            case "sphere":
                float r = Radius(args);
                return 4f / 3 * Mathf.PI * r * r * r;
            case "cylinder":
                float cr = Radius(args);
                return Mathf.PI * cr * cr * Positive(args, "height");
            case "capsule":
                float pr = Radius(args);
                float length = Vector3.Distance(Point(args, "axis_start"), Point(args, "axis_end"));
                return Mathf.PI * pr * pr * length + 4f / 3 * Mathf.PI * pr * pr * pr;
            default:
                throw new McpException("shape must be 'box', 'sphere', 'cylinder' or 'capsule'");
        }
    }

    static Bond.BrushShape Shape(string shape, JObject args)
    {
        switch (shape)
        {
            case "box":
                Vector3 center = Point(args, "center");
                Vector3 half = Size(args) / 2;
                return Bond.BrushShape.Box(center - half, center + half);
            case "sphere":
                return Bond.BrushShape.Sphere(Point(args, "center"), Radius(args));
            case "cylinder":
                return Bond.BrushShape.Cylinder(Point(args, "center"), Radius(args), Positive(args, "height"));
            default:
                return Bond.BrushShape.Capsule(Point(args, "axis_start"), Point(args, "axis_end"), Radius(args));
        }
    }

    static Vector3 Point(JObject args, string name)
    {
        if (!(args[name] is JArray point) || point.Count != 3)
            throw new McpException(name + " must be [x, y, z]");
        return new Vector3((float)point[0], (float)point[1], (float)point[2]);
    }

    static Vector3 Size(JObject args)
    {
        Vector3 size = Point(args, "size");
        if (size.x <= 0 || size.y <= 0 || size.z <= 0)
            throw new McpException("size must be positive in x, y and z");
        return size;
    }

    static float Radius(JObject args)
    {
        return Positive(args, "radius");
    }

    static float Positive(JObject args, string name)
    {
        JToken token = args[name];
        if (token == null || token.Type == JTokenType.Null || (float)token <= 0)
            throw new McpException(name + " must be a positive number in meters");
        return (float)token;
    }
}
