// Ports, auxiliary edge weights and physical route extraction.
#include "PerfectMatching.h"
#include "event_limits.hpp"
#include "policy_deadline.hpp"
#include <algorithm>
#include <cmath>
#include <chrono>
#include <cstdint>
#include <iostream>
#include <iomanip>
#include <functional>
#include <limits>
#include <memory>
#include <sstream>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <vector>
#include <sys/wait.h>
#include <unistd.h>
using Clock = std::chrono::steady_clock;
static double ms(Clock::time_point a, Clock::time_point b)
{
    return std::chrono::duration<double, std::milli>(b - a).count();
}
struct Edge
{
    int u, v, p = -1, cross = -1;
    bool alive = true;
};
struct AuxEdge
{
    int u, v, cost;
};
static std::pair<std::string, std::string> aux_hashes(const std::vector<AuxEdge> &edges)
{
    uint64_t hs = 1469598103934665603ULL, hc = hs;
    auto mix = [](uint64_t &h, uint64_t x)
    {
        for (int b = 0; b < 8; ++b)
        {
            h ^= (x >> (8 * b)) & 255;
            h *= 1099511628211ULL;
        }
    };
    for (auto e : edges)
    {
        mix(hs, e.u);
        mix(hs, e.v);
        mix(hc, e.cost);
    }
    std::ostringstream a, b;
    a << std::hex << std::setfill('0') << std::setw(16) << hs;
    b << std::hex << std::setfill('0') << std::setw(16) << hc;
    return {a.str(), b.str()};
}
static void connected(int n, const std::vector<Edge> &es, const std::vector<char> &alive)
{
    std::vector<std::vector<int>> a(n);
    for (size_t i = 0; i < es.size(); ++i)
        if (alive[i])
        {
            a[es[i].u].push_back(es[i].v);
            a[es[i].v].push_back(es[i].u);
        }
    std::vector<char> seen(n);
    std::vector<int> q{0};
    seen[0] = 1;
    for (size_t i = 0; i < q.size(); ++i)
        for (int v : a[q[i]])
            if (!seen[v])
            {
                seen[v] = 1;
                q.push_back(v);
            }
    if (q.size() != size_t(n))
        throw std::runtime_error("disconnected_out_of_scope");
}
template <class T> static void json_vector(std::ostream &o, const std::vector<T> &v)
{
    o << '[';
    for (size_t i = 0; i < v.size(); ++i)
    {
        if (i)
            o << ',';
        o << v[i];
    }
    o << ']';
}
static void json_paths(std::ostream &o, const std::vector<std::vector<int>> &v)
{
    o << '[';
    for (size_t i = 0; i < v.size(); ++i)
    {
        if (i)
            o << ',';
        json_vector(o, v[i]);
    }
    o << ']';
}
struct Routes
{
    long length = 0;
    std::vector<std::vector<int>> paths, edge_paths;
};
static Routes routes(int n, const std::vector<Edge> &es, const std::vector<char> &S,
                     const std::vector<char> &J)
{
    struct Arc
    {
        int v, copy;
    };
    std::vector<std::vector<Arc>> adj(n + 1);
    std::vector<int> physical;
    auto add = [&](int u, int v, int id)
    {
        int copy = physical.size();
        physical.push_back(id);
        adj[u].push_back({v, copy});
        adj[v].push_back({u, copy});
    };
    for (size_t i = 0; i < es.size(); ++i)
        if (es[i].alive)
            for (int c = 0; c < 1 + int(J[i]); ++c)
                add(es[i].u, es[i].v, i);
    int odd = 0, start = -1;
    for (int v = 0; v < n; ++v)
    {
        if (S[v] && !adj[v].empty() && start < 0)
            start = v;
        if (adj[v].size() % 2)
        {
            if (!S[v])
                throw std::runtime_error("non-probe odd parity");
            ++odd;
            add(n, v, -1);
        }
    }
    Routes r;
    if (odd)
        start = n;
    if (start < 0)
    {
        if (!physical.empty())
            throw std::runtime_error("no probe route start");
        return r;
    }
    std::vector<char> used(physical.size());
    std::vector<size_t> next(n + 1);
    std::vector<int> stack{start}, incoming{-1}, tour, tour_edges;
    while (!stack.empty())
    {
        int u = stack.back();
        while (next[u] < adj[u].size() && used[adj[u][next[u]].copy])
            ++next[u];
        if (next[u] == adj[u].size())
        {
            tour.push_back(u);
            tour_edges.push_back(incoming.back());
            stack.pop_back();
            incoming.pop_back();
        }
        else
        {
            Arc a = adj[u][next[u]++];
            used[a.copy] = 1;
            stack.push_back(a.v);
            incoming.push_back(a.copy);
        }
    }
    if (std::find(used.begin(), used.end(), 0) != used.end())
        throw std::runtime_error("Euler coverage failed");
    std::reverse(tour.begin(), tour.end());
    std::reverse(tour_edges.begin(), tour_edges.end());
    std::vector<int> path, ids;
    auto flush = [&]()
    {
        if (!ids.empty())
        {
            if (!S[path.front()] || !S[path.back()])
                throw std::runtime_error("route endpoint failed");
            r.length += ids.size();
            r.paths.push_back(std::move(path));
            r.edge_paths.push_back(std::move(ids));
        }
        path.clear();
        ids.clear();
    };
    if (!odd)
    {
        path = tour;
        for (size_t j = 1; j < tour.size(); ++j)
            ids.push_back(physical[tour_edges[j]]);
        flush();
    }
    else
        for (size_t j = 0; j < tour.size(); ++j)
        {
            if (tour[j] == n)
            {
                flush();
                continue;
            }
            if (path.empty())
                path.push_back(tour[j]);
            else
            {
                ids.push_back(physical[tour_edges[j]]);
                path.push_back(tour[j]);
            }
        }
    flush();
    return r;
}
static std::string digest(const std::vector<Edge> &es, PerfectMatching *pm, int Q)
{
    uint64_t h = 1469598103934665603ULL;
    auto mix = [&](uint64_t x)
    {
        for (int b = 0; b < 8; ++b)
        {
            h ^= (x >> (b * 8)) & 255;
            h *= 1099511628211ULL;
        }
    };
    for (const auto &e : es)
        mix(e.alive);
    if (pm)
        for (int a = 0; a < Q; ++a)
            mix(pm->GetSolution(a));
    std::ostringstream o;
    o << std::hex << h;
    return o.str();
}
