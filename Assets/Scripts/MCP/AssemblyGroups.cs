using System;
using System.Collections.Generic;
using Unity.Burst;
using Unity.Collections;
using Unity.Jobs;
using Unity.Mathematics;
using UnityEngine;

// Groups of the assembly's blocks, for get_assembly_groups: blocks whose centers are at most a link distance apart
// belong to one group (connected components), and on request a group is cut into storeys at its floor slabs.
// Burst jobs do the per-block work, so hundreds of thousands of blocks take a fraction of a second.
public static class AssemblyGroups
{
    public class Group
    {
        public int component;   // connected component; components are numbered by size, largest first
        public int storey = -1; // storey within the component, from the bottom; -1 when not split
        public int blocks;
        public Vector3 centroid; // mean of the block centers, world space
        public Vector3 min;      // block centers' bounds, world space
        public Vector3 max;
        public int[] typeCounts; // blocks per part type of the bond
    }

    public class Result
    {
        public float linkDistance;
        public List<Group> groups;
        public int components;
    }

    // Default link distance: this factor times the bond's neighbour distance. On a cube grid it links blocks that touch
    // at a face, edge or corner and blocks one empty cell apart, so a brush's leftovers stay with what they belong to
    public const float DefaultLinkFactor = 2f;

    // A storey is at least this high; lower cuts are dropped, so a roof slab stays with the storey below it
    public const float MinStoreyHeight = 2f;

    static Bond cachedBond;
    static float cachedScale;
    static float cachedNeighbourDistance;

    // The smallest center distance that connects all blocks of a filled bond: the longest edge of the minimum spanning
    // tree over 2 x 2 x 2 bond cells, so it covers the links between neighbouring cells too. Cached per bond and scale.
    public static float NeighbourDistance(Bond bond)
    {
        if (bond == cachedBond && bond.Scale == cachedScale)
            return cachedNeighbourDistance;

        Vector3[] offsets = bond.GetCellBlockOffsets();
        Vector3 cell = bond.CellSize;
        float distance;

        if (offsets.Length == 0)
            distance = Mathf.Max(bond.XSpacing, bond.YSpacing, bond.ZSpacing);
        else
        {
            NativeArray<float3> points = new NativeArray<float3>(offsets.Length * 8, Allocator.TempJob);
            NativeArray<float> result = new NativeArray<float>(1, Allocator.TempJob);
            try
            {
                int p = 0;
                for (int x = 0; x < 2; ++x)
                    for (int y = 0; y < 2; ++y)
                        for (int z = 0; z < 2; ++z)
                            foreach (Vector3 offset in offsets)
                                points[p++] = (float3)offset + new float3(x * cell.x, y * cell.y, z * cell.z);

                new SpanningTreeJob { points = points, longest = result }.Run();
                distance = result[0];
            }
            finally
            {
                points.Dispose();
                result.Dispose();
            }
        }

        cachedBond = bond;
        cachedScale = bond.Scale;
        cachedNeighbourDistance = distance;
        return distance;
    }

    public static float DefaultLinkDistance(Bond bond)
    {
        return NeighbourDistance(bond) * DefaultLinkFactor;
    }

    // keys and types: the placed blocks' grid keys and part types. linkDistance <= 0 takes the bond's default
    public static Result Compute(Bond bond, PositionKey[] keys, int[] types, float linkDistance, bool splitStoreys)
    {
        if (linkDistance <= 0)
            linkDistance = DefaultLinkDistance(bond);

        int n = keys.Length;
        int typeCount = Mathf.Max(1, bond.PartPrefabs.Length);
        float res = bond.ContainerRes;

        // Positions relative to the first block, in meters, so floats keep their precision far from the origin
        PositionKey origin = keys[0];
        Vector3 originWorld = new Vector3(origin.x / res, origin.y / res, origin.z / res) + bond.Offset;

        NativeArray<float3> positions = new NativeArray<float3>(n, Allocator.TempJob);
        NativeArray<int> blockTypes = new NativeArray<int>(n, Allocator.TempJob);
        NativeArray<int> labels = new NativeArray<int>(n, Allocator.TempJob);
        NativeArray<int> componentCount = new NativeArray<int>(1, Allocator.TempJob);
        NativeArray<int> cellOf = new NativeArray<int>(n, Allocator.TempJob);
        NativeArray<int> sorted = new NativeArray<int>(n, Allocator.TempJob);
        NativeParallelHashMap<int3, int> cellIndex = new NativeParallelHashMap<int3, int>(n, Allocator.TempJob);
        NativeList<int3> cellCoords = new NativeList<int3>(Allocator.TempJob);
        NativeList<int> cellStart = new NativeList<int>(Allocator.TempJob);
        NativeList<int> parent = new NativeList<int>(Allocator.TempJob);

        try
        {
            for (int i = 0; i < n; ++i)
            {
                positions[i] = new float3((keys[i].x - origin.x) / res, (keys[i].y - origin.y) / res, (keys[i].z - origin.z) / res);
                blockTypes[i] = Mathf.Clamp(types[i], 0, typeCount - 1);
            }

            new LinkJob
            {
                positions = positions,
                linkDistance = linkDistance,
                cellOf = cellOf,
                sorted = sorted,
                cellIndex = cellIndex,
                cellCoords = cellCoords,
                cellStart = cellStart,
                parent = parent,
                labels = labels,
                componentCount = componentCount
            }.Run();

            int components = componentCount[0];
            Stats stats = Stats.Run(positions, labels, blockTypes, components, typeCount);

            // Components by size, largest first
            int[] order = new int[components];
            for (int c = 0; c < components; ++c)
                order[c] = c;
            Array.Sort(order, (a, b) => stats.counts[b] != stats.counts[a] ? stats.counts[b].CompareTo(stats.counts[a]) : a.CompareTo(b));
            int[] rank = new int[components];
            for (int r = 0; r < components; ++r)
                rank[order[r]] = r;

            List<Group> groups;
            try
            {
                if (splitStoreys)
                    groups = SplitStoreys(bond, positions, labels, blockTypes, stats, rank, typeCount, originWorld);
                else
                {
                    groups = new List<Group>(components);
                    for (int r = 0; r < components; ++r)
                        groups.Add(stats.ToGroup(order[r], r, -1, typeCount, originWorld));
                }
            }
            finally
            {
                stats.Dispose();
            }

            groups.Sort((a, b) => a.component != b.component ? a.component.CompareTo(b.component) : a.storey.CompareTo(b.storey));
            return new Result { linkDistance = linkDistance, groups = groups, components = components };
        }
        finally
        {
            positions.Dispose();
            blockTypes.Dispose();
            labels.Dispose();
            componentCount.Dispose();
            cellOf.Dispose();
            sorted.Dispose();
            cellIndex.Dispose();
            cellCoords.Dispose();
            cellStart.Dispose();
            parent.Dispose();
        }
    }

    // Cuts each component at the bottom of its floor slabs: height bins (one bond cell high, so a honeycomb's repeating
    // pattern doesn't alias) holding at least twice the median bin's blocks. Cuts closer than MinStoreyHeight to the
    // previous one or to the top are dropped. A component without slabs stays whole.
    static List<Group> SplitStoreys(Bond bond, NativeArray<float3> positions, NativeArray<int> labels, NativeArray<int> blockTypes,
        Stats stats, int[] rank, int typeCount, Vector3 originWorld)
    {
        int components = rank.Length;
        float binHeight = Mathf.Max(bond.CellSize.y, 0.01f);

        // Bins per component, laid out one after the other
        NativeArray<int> binStart = new NativeArray<int>(components + 1, Allocator.TempJob);
        NativeArray<float> binBase = new NativeArray<float>(components, Allocator.TempJob);
        int bins = 0;
        for (int c = 0; c < components; ++c)
        {
            binStart[c] = bins;
            binBase[c] = stats.mins[c].y;
            float height = stats.maxs[c].y - stats.mins[c].y;
            if (height >= 2 * MinStoreyHeight)
                bins += (int)math.floor(height / binHeight) + 1;
        }
        binStart[components] = bins;

        NativeArray<int> histogram = new NativeArray<int>(math.max(bins, 1), Allocator.TempJob);
        NativeArray<int> storeyLabels = new NativeArray<int>(positions.Length, Allocator.TempJob);
        try
        {
            new HistogramJob
            {
                positions = positions,
                labels = labels,
                binStart = binStart,
                binBase = binBase,
                binHeight = binHeight,
                histogram = histogram
            }.Run();

            // Cut heights per component, relative to its bottom
            List<float>[] cuts = new List<float>[components];
            for (int c = 0; c < components; ++c)
                cuts[c] = FindCuts(histogram, binStart[c], binStart[c + 1] - binStart[c], binHeight, stats.maxs[c].y - stats.mins[c].y);

            // A label per (component, storey)
            int[] labelStart = new int[components + 1];
            int storeyCount = 0;
            for (int c = 0; c < components; ++c)
            {
                labelStart[c] = storeyCount;
                storeyCount += cuts[c].Count + 1;
            }
            labelStart[components] = storeyCount;

            List<float> flatCuts = new List<float>();
            int[] cutStart = new int[components + 1];
            for (int c = 0; c < components; ++c)
            {
                cutStart[c] = flatCuts.Count;
                flatCuts.AddRange(cuts[c]);
            }
            cutStart[components] = flatCuts.Count;

            NativeArray<float> cutArray = new NativeArray<float>(math.max(flatCuts.Count, 1), Allocator.TempJob);
            NativeArray<int> cutStartArray = new NativeArray<int>(cutStart, Allocator.TempJob);
            NativeArray<int> labelStartArray = new NativeArray<int>(labelStart, Allocator.TempJob);
            try
            {
                for (int i = 0; i < flatCuts.Count; ++i)
                    cutArray[i] = flatCuts[i];

                new StoreyLabelJob
                {
                    positions = positions,
                    labels = labels,
                    binBase = binBase,
                    cuts = cutArray,
                    cutStart = cutStartArray,
                    labelStart = labelStartArray,
                    storeyLabels = storeyLabels
                }.Schedule(positions.Length, 1024).Complete();
            }
            finally
            {
                cutArray.Dispose();
                cutStartArray.Dispose();
                labelStartArray.Dispose();
            }

            Stats storeyStats = Stats.Run(positions, storeyLabels, blockTypes, storeyCount, typeCount);
            try
            {
                List<Group> groups = new List<Group>(storeyCount);
                for (int c = 0; c < components; ++c)
                {
                    bool split = cuts[c].Count > 0;
                    for (int s = labelStart[c]; s < labelStart[c + 1]; ++s)
                        if (storeyStats.counts[s] > 0)
                            groups.Add(storeyStats.ToGroup(s, rank[c], split ? s - labelStart[c] : -1, typeCount, originWorld));
                }
                return groups;
            }
            finally
            {
                storeyStats.Dispose();
            }
        }
        finally
        {
            binStart.Dispose();
            binBase.Dispose();
            histogram.Dispose();
            storeyLabels.Dispose();
        }
    }

    static List<float> FindCuts(NativeArray<int> histogram, int start, int count, float binHeight, float height)
    {
        List<float> cuts = new List<float>();
        if (count < 3)
            return cuts;

        List<int> filled = new List<int>();
        for (int b = 0; b < count; ++b)
            if (histogram[start + b] > 0)
                filled.Add(histogram[start + b]);
        if (filled.Count < 3)
            return cuts;
        filled.Sort();
        float slab = 2f * filled[filled.Count / 2];

        // The bottom of each run of slab bins
        float previous = 0;
        bool inSlab = false;
        for (int b = 0; b < count; ++b)
        {
            bool isSlab = histogram[start + b] >= slab;
            if (isSlab && !inSlab)
            {
                float cut = b * binHeight;
                if (cut - previous >= MinStoreyHeight)
                {
                    cuts.Add(cut);
                    previous = cut;
                }
            }
            inSlab = isSlab;
        }

        // What lies above the last cut is too low for a storey: a roof, which belongs to the storey below
        if (cuts.Count > 0 && height - cuts[cuts.Count - 1] < MinStoreyHeight)
            cuts.RemoveAt(cuts.Count - 1);

        return cuts;
    }

    // Per-label block counts, sums, bounds and part types
    struct Stats : IDisposable
    {
        public NativeArray<int> counts;
        public NativeArray<double3> sums;
        public NativeArray<float3> mins;
        public NativeArray<float3> maxs;
        public NativeArray<int> typeCounts;

        public static Stats Run(NativeArray<float3> positions, NativeArray<int> labels, NativeArray<int> types, int labelCount, int typeCount)
        {
            Stats stats = new Stats
            {
                counts = new NativeArray<int>(math.max(labelCount, 1), Allocator.TempJob),
                sums = new NativeArray<double3>(math.max(labelCount, 1), Allocator.TempJob),
                mins = new NativeArray<float3>(math.max(labelCount, 1), Allocator.TempJob),
                maxs = new NativeArray<float3>(math.max(labelCount, 1), Allocator.TempJob),
                typeCounts = new NativeArray<int>(math.max(labelCount * typeCount, 1), Allocator.TempJob)
            };

            new StatsJob
            {
                positions = positions,
                labels = labels,
                types = types,
                typeCount = typeCount,
                counts = stats.counts,
                sums = stats.sums,
                mins = stats.mins,
                maxs = stats.maxs,
                typeCounts = stats.typeCounts
            }.Run();
            return stats;
        }

        public Group ToGroup(int label, int component, int storey, int typeCount, Vector3 originWorld)
        {
            int[] perType = new int[typeCount];
            for (int t = 0; t < typeCount; ++t)
                perType[t] = typeCounts[label * typeCount + t];

            return new Group
            {
                component = component,
                storey = storey,
                blocks = counts[label],
                centroid = (Vector3)(float3)(sums[label] / counts[label]) + originWorld,
                min = (Vector3)mins[label] + originWorld,
                max = (Vector3)maxs[label] + originWorld,
                typeCounts = perType
            };
        }

        public void Dispose()
        {
            counts.Dispose();
            sums.Dispose();
            mins.Dispose();
            maxs.Dispose();
            typeCounts.Dispose();
        }
    }

    // Connected components of the blocks closer than linkDistance. Blocks are binned into cubes of linkDistance / sqrt 3,
    // whose diagonal is linkDistance, so a cube's blocks are all linked and union-find runs over cubes, not blocks.
    // Two cubes up to two apart are joined at the first pair of their blocks within reach, and not tested at all once
    // they are in one component already, so a large link distance stays fast too.
    [BurstCompile]
    struct LinkJob : IJob
    {
        [ReadOnly] public NativeArray<float3> positions;
        public float linkDistance;

        public NativeArray<int> cellOf;
        public NativeArray<int> sorted;
        public NativeParallelHashMap<int3, int> cellIndex;
        public NativeList<int3> cellCoords;
        public NativeList<int> cellStart;
        public NativeList<int> parent;

        public NativeArray<int> labels;
        public NativeArray<int> componentCount;

        public void Execute()
        {
            int n = positions.Length;
            float cellSize = linkDistance / math.sqrt(3f);
            float inverse = 1f / cellSize;
            float limit = linkDistance * linkDistance;

            // Bin the blocks: cell per block, then blocks sorted by cell (counting sort)
            for (int i = 0; i < n; ++i)
            {
                int3 coord = (int3)math.floor(positions[i] * inverse);
                if (!cellIndex.TryGetValue(coord, out int c))
                {
                    c = cellCoords.Length;
                    cellIndex.Add(coord, c);
                    cellCoords.Add(coord);
                    cellStart.Add(0);
                }
                cellOf[i] = c;
                cellStart[c] = cellStart[c] + 1;
            }

            int cells = cellCoords.Length;
            int sum = 0;
            for (int c = 0; c < cells; ++c)
            {
                int count = cellStart[c];
                cellStart[c] = sum;
                sum += count;
            }
            cellStart.Add(sum);

            NativeArray<int> fill = new NativeArray<int>(cells, Allocator.Temp);
            for (int c = 0; c < cells; ++c)
                fill[c] = cellStart[c];
            for (int i = 0; i < n; ++i)
            {
                int c = cellOf[i];
                sorted[fill[c]] = i;
                fill[c] = fill[c] + 1;
            }
            fill.Dispose();

            // Neighbouring cells, each pair once: offsets after (0, 0, 0) in lexicographic order whose cells can hold
            // blocks within reach
            NativeList<int3> neighbours = new NativeList<int3>(62, Allocator.Temp);
            for (int x = -2; x <= 2; ++x)
                for (int y = -2; y <= 2; ++y)
                    for (int z = -2; z <= 2; ++z)
                    {
                        bool forward = x > 0 || (x == 0 && (y > 0 || (y == 0 && z > 0)));
                        float3 gap = math.max(math.abs(new float3(x, y, z)) - 1, 0) * cellSize;
                        if (forward && math.lengthsq(gap) <= limit)
                            neighbours.Add(new int3(x, y, z));
                    }

            parent.ResizeUninitialized(cells);
            for (int c = 0; c < cells; ++c)
                parent[c] = c;

            for (int a = 0; a < cells; ++a)
            {
                int3 coord = cellCoords[a];
                for (int k = 0; k < neighbours.Length; ++k)
                {
                    if (!cellIndex.TryGetValue(coord + neighbours[k], out int b))
                        continue;

                    int rootA = Find(a);
                    int rootB = Find(b);
                    if (rootA != rootB && Linked(a, b, limit))
                        parent[rootB] = rootA;
                }
            }
            neighbours.Dispose();

            // Components numbered in order of first appearance
            NativeArray<int> component = new NativeArray<int>(cells, Allocator.Temp);
            for (int c = 0; c < cells; ++c)
                component[c] = -1;
            int components = 0;
            for (int i = 0; i < n; ++i)
            {
                int root = Find(cellOf[i]);
                if (component[root] < 0)
                    component[root] = components++;
                labels[i] = component[root];
            }
            component.Dispose();
            componentCount[0] = components;
        }

        int Find(int c)
        {
            while (parent[c] != c)
            {
                int grandparent = parent[parent[c]];
                parent[c] = grandparent;
                c = grandparent;
            }
            return c;
        }

        bool Linked(int a, int b, float limit)
        {
            for (int i = cellStart[a]; i < cellStart[a + 1]; ++i)
            {
                float3 p = positions[sorted[i]];
                for (int j = cellStart[b]; j < cellStart[b + 1]; ++j)
                    if (math.lengthsq(p - positions[sorted[j]]) <= limit)
                        return true;
            }
            return false;
        }
    }

    [BurstCompile]
    struct StatsJob : IJob
    {
        [ReadOnly] public NativeArray<float3> positions;
        [ReadOnly] public NativeArray<int> labels;
        [ReadOnly] public NativeArray<int> types;
        public int typeCount;

        public NativeArray<int> counts;
        public NativeArray<double3> sums;
        public NativeArray<float3> mins;
        public NativeArray<float3> maxs;
        public NativeArray<int> typeCounts;

        public void Execute()
        {
            for (int g = 0; g < counts.Length; ++g)
            {
                mins[g] = new float3(float.MaxValue);
                maxs[g] = new float3(float.MinValue);
            }

            for (int i = 0; i < positions.Length; ++i)
            {
                int g = labels[i];
                float3 p = positions[i];
                counts[g] = counts[g] + 1;
                sums[g] = sums[g] + p;
                mins[g] = math.min(mins[g], p);
                maxs[g] = math.max(maxs[g], p);
                int t = g * typeCount + types[i];
                typeCounts[t] = typeCounts[t] + 1;
            }
        }
    }

    // Blocks per height bin of each component that is split (one with bins)
    [BurstCompile]
    struct HistogramJob : IJob
    {
        [ReadOnly] public NativeArray<float3> positions;
        [ReadOnly] public NativeArray<int> labels;
        [ReadOnly] public NativeArray<int> binStart;
        [ReadOnly] public NativeArray<float> binBase;
        public float binHeight;
        public NativeArray<int> histogram;

        public void Execute()
        {
            for (int i = 0; i < positions.Length; ++i)
            {
                int c = labels[i];
                int count = binStart[c + 1] - binStart[c];
                if (count == 0)
                    continue;

                int bin = math.clamp((int)math.floor((positions[i].y - binBase[c]) / binHeight), 0, count - 1);
                histogram[binStart[c] + bin] = histogram[binStart[c] + bin] + 1;
            }
        }
    }

    // Label per block: its component's first storey label plus the cuts below it
    [BurstCompile]
    struct StoreyLabelJob : IJobParallelFor
    {
        [ReadOnly] public NativeArray<float3> positions;
        [ReadOnly] public NativeArray<int> labels;
        [ReadOnly] public NativeArray<float> binBase;
        [ReadOnly] public NativeArray<float> cuts;
        [ReadOnly] public NativeArray<int> cutStart;
        [ReadOnly] public NativeArray<int> labelStart;
        [WriteOnly] public NativeArray<int> storeyLabels;

        public void Execute(int i)
        {
            int c = labels[i];
            float height = positions[i].y - binBase[c];
            int storey = 0;
            for (int k = cutStart[c]; k < cutStart[c + 1] && height >= cuts[k]; ++k)
                ++storey;
            storeyLabels[i] = labelStart[c] + storey;
        }
    }

    // Prim's algorithm on the complete graph of the points; the longest edge of the tree it builds
    [BurstCompile]
    struct SpanningTreeJob : IJob
    {
        [ReadOnly] public NativeArray<float3> points;
        public NativeArray<float> longest;

        public void Execute()
        {
            int n = points.Length;
            NativeArray<float> best = new NativeArray<float>(n, Allocator.Temp);
            NativeArray<bool> done = new NativeArray<bool>(n, Allocator.Temp);
            for (int i = 0; i < n; ++i)
                best[i] = float.MaxValue;
            best[0] = 0;

            float longestSquared = 0;
            for (int k = 0; k < n; ++k)
            {
                int u = -1;
                for (int i = 0; i < n; ++i)
                    if (!done[i] && (u < 0 || best[i] < best[u]))
                        u = i;

                done[u] = true;
                longestSquared = math.max(longestSquared, best[u]);

                for (int v = 0; v < n; ++v)
                    if (!done[v])
                        best[v] = math.min(best[v], math.lengthsq(points[u] - points[v]));
            }

            longest[0] = math.sqrt(longestSquared);
            best.Dispose();
            done.Dispose();
        }
    }
}
