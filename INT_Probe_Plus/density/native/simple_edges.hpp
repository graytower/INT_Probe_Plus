#pragma once
#include <algorithm>
#include <cstdint>
#include <stdexcept>
#include <unordered_set>
struct SimpleEdges
{
    std::unordered_set<uint64_t> seen;
    void insert(int u, int v, int n)
    {
        if (u < 0 || v < 0 || u >= n || v >= n || u == v ||
            !seen.insert((uint64_t(std::min(u, v)) << 32) | uint32_t(std::max(u, v))).second)
            throw std::runtime_error("invalid_or_parallel_physical_edge");
    }
};
