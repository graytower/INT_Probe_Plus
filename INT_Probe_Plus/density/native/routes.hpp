#pragma once
#include <algorithm>
#include <stdexcept>
#include <utility>
#include <vector>

// Split a Hierholzer circuit by a temporary hub joined to every odd probe.
// The temporary hub is not used when all degrees are even. Edge copies get
// distinct local IDs regardless of their physical endpoints.
struct Routes
{
    long length = 0;
    std::vector<std::vector<int>> paths;
};
class Euler
{
    using Arc = std::pair<int, int>;
    int hub;
    std::vector<std::vector<Arc>> adj;
    std::vector<char> used;

  public:
    explicit Euler(int n) : hub(n), adj(n + 1) {}
    void add(int u, int v)
    {
        int id = int(used.size());
        used.push_back(0);
        adj[u].push_back({v, id});
        adj[v].push_back({u, id});
    }
    template <typename ProbeMask> Routes extract(const ProbeMask &probes)
    {
        Routes out;
        out.length = long(used.size());
        if (!out.length)
            return out;
        int start = -1;
        for (int u = 0; u < hub; ++u)
        {
            if (probes[u] && start < 0 && !adj[u].empty())
                start = u;
            if (adj[u].size() % 2)
            {
                if (!probes[u])
                    throw std::runtime_error("nonprobe_odd_after_decode");
                add(hub, u);
            }
        }
        if (start < 0)
            throw std::runtime_error("no_nonisolated_probe");
        if (!adj[hub].empty())
            start = hub;
        std::vector<size_t> cursor(hub + 1, 0);
        std::vector<int> stack(1, start), circuit;
        while (!stack.empty())
        {
            int u = stack.back();
            auto &index = cursor[u];
            while (index < adj[u].size() && used[adj[u][index].second])
                ++index;
            if (index == adj[u].size())
            {
                circuit.push_back(u);
                stack.pop_back();
            }
            else
            {
                auto edge = adj[u][index++];
                used[edge.second] = 1;
                stack.push_back(edge.first);
            }
        }
        if (circuit.size() != used.size() + 1)
            throw std::runtime_error("euler_residual_edges");
        std::reverse(circuit.begin(), circuit.end());
        if (start != hub)
            out.paths.push_back(std::move(circuit));
        else
        {
            std::vector<int> current;
            for (int u : circuit)
            {
                if (u == hub)
                {
                    if (current.size() > 1)
                        out.paths.push_back(std::move(current));
                    current.clear();
                }
                else
                    current.push_back(u);
            }
        }
        long hops = 0;
        for (const auto &path : out.paths)
        {
            if (path.size() < 2 || !probes[path.front()] || !probes[path.back()])
                throw std::runtime_error("invalid_path_endpoint");
            hops += long(path.size()) - 1;
        }
        if (hops != out.length)
            throw std::runtime_error("Euler_length_mismatch");
        return out;
    }
};
