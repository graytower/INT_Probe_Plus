// Run the original MDCPP-set algorithm and split the augmented graph into trails.
#include <algorithm>
#include <chrono>
#include <iomanip>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>
#include "original_timing.hpp"
#include "event_limits.hpp"
#include "policy_deadline.hpp"
#define private public
#include "MDCPPWithSet.h"
#undef private
using std::vector;
using Edge = std::pair<int, int>;
static std::string request_id, expected_fhash;
static uint64_t worker_generation = 0, recomputations = 0;
static EventLimits limits;
static vector<vector<int>> fixed_routes(const vector<vector<int>> &graph, const vector<int> &probes)
{
    const int n = graph.size(), hub = n;
    vector<vector<Edge>> adj(n + 1);
    vector<char> used;
    auto add = [&](int u, int v)
    {
        int id = used.size();
        used.push_back(0);
        adj[u].push_back({v, id});
        adj[v].push_back({u, id});
    };
    long physical = 0;
    for (int u = 0; u < n; ++u)
        for (int v = u + 1; v < n; ++v)
            for (int c = 0; c < graph[u][v]; ++c)
            {
                add(u, v);
                ++physical;
            }
    if (!physical)
        return {};
    int odd = 0, start = -1;
    for (int u = 0; u < n; ++u)
    {
        if (probes[u] && start < 0 && !adj[u].empty())
            start = u;
        if (adj[u].size() % 2)
        {
            if (!probes[u])
                throw std::runtime_error("nonprobe_odd_after_decode");
            add(hub, u);
            ++odd;
        }
    }
    if (start < 0)
        throw std::runtime_error("no_nonisolated_probe");
    if (odd)
        start = hub;
    vector<size_t> cursor(n + 1, 0);
    vector<int> stack(1, start), circuit;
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
    if (!odd)
        return {circuit};
    vector<vector<int>> result;
    vector<int> current;
    for (int u : circuit)
    {
        if (u == hub)
        {
            if (current.size() > 1)
                result.push_back(std::move(current));
            current.clear();
        }
        else
            current.push_back(u);
    }
    return result;
}

struct Result
{
    int extra = 0, active_m = 0, before = 0, after = 0;
    long length = 0;
    double compute = 0, optimization = 0, cleanup = 0;
    vector<vector<int>> paths;
    vector<int> failed_ids;
};
static Result compute(int n, const vector<Edge> &edges, const vector<int> &probes,
                      vector<char> &failed, const vector<int> &fail, const vector<int> &restore,
                      bool initialization)
{
    auto begin = OriginalClock::now();
    Result out;
    out.before = std::count(failed.begin(), failed.end(), 1);
    if (!initialization)
        limits.check(out.before, fail.size(), restore.size());
    vector<char> next = failed, changed(failed.size(), 0);
    for (int id : fail)
    {
        if (id < 0 || id >= int(failed.size()) || changed[id] || failed[id])
            throw std::runtime_error("duplicate_or_already_failed");
        changed[id] = 1;
        next[id] = 1;
    }
    for (int id : restore)
    {
        if (id < 0 || id >= int(failed.size()) || changed[id] || !failed[id])
            throw std::runtime_error("duplicate_or_not_failed");
        changed[id] = 1;
        next[id] = 0;
    }
    vector<vector<int>> graph(n, vector<int>(n, 0));
    vector<int> S(n, 0);
    for (int p : probes)
        S[p] = 1;
    for (size_t id = 0; id < edges.size(); ++id)
        if (!next[id])
        {
            int u = edges[id].first, v = edges[id].second;
            graph[u][v] = graph[v][u] = 1;
            ++out.active_m;
        }
        else
            out.failed_ids.push_back(id);
    // Required physical input connectivity, charged equally as input admission.
    vector<char> seen(n, 0);
    vector<int> todo(1, 0);
    seen[0] = 1;
    for (size_t i = 0; i < todo.size(); ++i)
        for (int v = 0; v < n; ++v)
            if (graph[todo[i]][v] && !seen[v])
            {
                seen[v] = 1;
                todo.push_back(v);
            }
    if (todo.size() != size_t(n))
        throw std::runtime_error("disconnected_out_of_scope");
    original_phase = OriginalTimings{};
    policy_deadline::set_phase(policy_deadline::solve);
    // Local scope deliberately destroys every author instance before native_compute ends.
    {
        MDCPPWithSet solver;
        ++recomputations;
        if (solver.solveMDCPP(graph, S) < 0)
            throw std::runtime_error("author_solveMDCPP_error");
        out.extra = solver.cost;
        out.optimization = original_elapsed(begin, OriginalClock::now());
        policy_deadline::complete_optimization();
        policy_deadline::set_phase(policy_deadline::route);
        out.paths = fixed_routes(solver.graph, S);
        // Minimal output assertions only; independent coverage audit is external.
        for (const auto &path : out.paths)
        {
            if (path.size() < 2 || !S[path.front()] || !S[path.back()])
                throw std::runtime_error("invalid_path_endpoint");
            out.length += path.size() - 1;
        }
        if (out.length != out.active_m + out.extra)
            throw std::runtime_error("route_length_mismatch");
    }
    policy_deadline::set_phase(policy_deadline::cleanup);
    auto cleanup_begin = OriginalClock::now();
    vector<vector<int>>().swap(graph);
    vector<int>().swap(S);
    vector<char>().swap(changed);
    vector<char>().swap(seen);
    vector<int>().swap(todo);
    failed.swap(next);
    vector<char>().swap(next);
    out.after = out.failed_ids.size();
    out.cleanup = original_elapsed(cleanup_begin, OriginalClock::now());
    out.compute = original_elapsed(begin, OriginalClock::now());
    return out;
}
static void output(const Result &x, bool initialization)
{
    policy_deadline::set_phase(policy_deadline::output);
    std::cout
        << std::setprecision(15) << "{\"type\":\""
        << (initialization ? "initialization" : "event_result")
        << "\",\"method\":\"original_full_route_fixed\",\"policy_id\":\"original_full_route_fixed\",\"status\":\"ok\",\"request_id\":\""
        << request_id << "\",\"worker_generation\":" << worker_generation << ",\"F_after_hash\":\""
        << expected_fhash << "\",\"failed_count_before\":" << x.before
        << ",\"failed_count_after\":" << x.after << ",\"extra_cost\":" << x.extra
        << ",\"total_length\":" << x.length << ",\"objective\":" << x.length
        << ",\"optimization_ms\":" << x.optimization << ",\"native_compute_ms\":" << x.compute
        << ",\"cleanup_ms\":" << x.cleanup
        << ",\"state_reuse\":false,\"commit_branch\":\"original_full_recompute\",\"full_recompute_index\":"
        << recomputations << ",\"failed_ids\":[";
    for (size_t i = 0; i < x.failed_ids.size(); ++i)
    {
        if (i)
            std::cout << ',';
        std::cout << x.failed_ids[i];
    }
    std::cout << "],\"paths\":[";
    for (size_t i = 0; i < x.paths.size(); ++i)
    {
        if (i)
            std::cout << ',';
        std::cout << '[';
        for (size_t j = 0; j < x.paths[i].size(); ++j)
        {
            if (j)
                std::cout << ',';
            std::cout << x.paths[i][j];
        }
        std::cout << ']';
    }
    std::cout << "]}\n" << std::flush;
}
static void identity(double &hard)
{
    if (!(std::cin >> request_id >> worker_generation >> expected_fhash >> hard))
        throw std::runtime_error("invalid_request_identity");
}
int main(int argc, char **argv)
{
    try
    {
        bool ready = false;
        for (int i = 1; i < argc; ++i)
        {
            std::string arg = argv[i];
            if (arg == "--ready")
                ready = true;
            else if (arg == "--limits" && i + 5 < argc)
            {
                limits.active = std::stoi(argv[++i]);
                limits.new_fail = std::stoi(argv[++i]);
                limits.restore = std::stoi(argv[++i]);
                limits.changes = std::stoi(argv[++i]);
                limits.empty = std::stoi(argv[++i]);
            }
            else
                throw std::runtime_error("unknown_argument");
        }
        limits.valid();
        policy_deadline::install();
        std::ios::sync_with_stdio(false);
        std::cin.tie(nullptr);
        if (ready)
            std::cout << "{\"type\":\"ready\",\"protocol\":\"sz-v1-original\"}\n" << std::flush;
        std::string command;
        double hard;
        int n, m, k, nf;
        if (!(std::cin >> command) || command != "INIT")
            throw std::runtime_error("expected_INIT");
        identity(hard);
        if (!(std::cin >> n >> m >> k >> nf) || n <= 0 || m < 0 || k <= 0 || k > n || nf < 0 ||
            nf > limits.active)
            throw std::runtime_error("invalid_graph_header");
        vector<Edge> edges(m);
        vector<int> probes(k);
        vector<char> failed(m, 0), is_probe(n, 0);
        vector<vector<char>> unique(n, vector<char>(n, 0));
        for (auto &e : edges)
        {
            if (!(std::cin >> e.first >> e.second) || e.first < 0 || e.second < 0 || e.first >= n ||
                e.second >= n || e.first == e.second || unique[e.first][e.second])
                throw std::runtime_error("invalid_or_parallel_physical_edge");
            unique[e.first][e.second] = unique[e.second][e.first] = 1;
        }
        for (int &p : probes)
        {
            if (!(std::cin >> p) || p < 0 || p >= n || is_probe[p])
                throw std::runtime_error("invalid_probe");
            is_probe[p] = 1;
        }
        for (int i = 0, id; i < nf; ++i)
        {
            if (!(std::cin >> id) || id < 0 || id >= m || failed[id])
                throw std::runtime_error("invalid_initial_failures");
            failed[id] = 1;
        }
        vector<vector<char>>().swap(unique);
        vector<char>().swap(is_probe);
        policy_deadline::start(request_id, worker_generation, expected_fhash, hard, -1);
        output(compute(n, edges, probes, failed, {}, {}, true), true);
        policy_deadline::stop();
        while (std::cin >> command)
        {
            identity(hard);
            policy_deadline::start(request_id, worker_generation, expected_fhash, hard, -1);
            if (command == "CLOSE")
            {
                policy_deadline::set_phase(policy_deadline::cleanup);
                auto begin = OriginalClock::now();
                vector<Edge>().swap(edges);
                vector<int>().swap(probes);
                vector<char>().swap(failed);
                std::cout << "{\"type\":\"cleanup\",\"status\":\"ok\",\"request_id\":\""
                          << request_id << "\",\"worker_generation\":" << worker_generation
                          << ",\"F_after_hash\":\"" << expected_fhash
                          << "\",\"cleanup_ms\":" << original_elapsed(begin, OriginalClock::now())
                          << "}\n"
                          << std::flush;
                policy_deadline::stop();
                return 0;
            }
            if (command != "EVENT")
                throw std::runtime_error("expected_EVENT_or_CLOSE");
            int a, r;
            if (!(std::cin >> a >> r) || a < 0 || r < 0 || static_cast<long long>(a) + r > m)
                throw std::runtime_error("invalid_event_header");
            vector<int> fail(a), restore(r);
            for (int &id : fail)
                if (!(std::cin >> id))
                    throw std::runtime_error("invalid_failure_list");
            for (int &id : restore)
                if (!(std::cin >> id))
                    throw std::runtime_error("invalid_restore_list");
            output(compute(n, edges, probes, failed, fail, restore, false), false);
            policy_deadline::stop();
        }
        return 0;
    }
    catch (const std::exception &e)
    {
        policy_deadline::stop();
        std::cerr << e.what() << '\n';
        return 3;
    }
}
