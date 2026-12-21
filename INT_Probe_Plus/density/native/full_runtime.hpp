#pragma once
#include <chrono>
#include <iomanip>
#include <iostream>
#include <sstream>
#include <string>
#include <unordered_map>
#include "routes.hpp"
#include "simple_edges.hpp"
#include "original_timing.hpp"
#include "event_limits.hpp"
#include "policy_deadline.hpp"

// Access the augmented graph for Euler trail extraction.
#define private public
#include "MDCPPWithSet.h"
#undef private
using Edge = std::pair<int, int>;
using Clock = OriginalClock;
using std::vector;

namespace full
{
static EventLimits limits;
static std::string request_id, expected_fhash;
static uint64_t worker_generation = 0, recomputations = 0;
struct Result
{
    int extra = 0, active_m = 0, before = 0, q = 0, closure_edges = 0;
    double compute = 0, optimization = 0;
    Routes routes;
    vector<int> failed_ids;
#ifdef DEBUG_CLOSURE
    std::string evidence;
    void capture(MDCPPWithSet &solver)
    {
        std::ostringstream s;
        auto ints = [&](const vector<int> &xs)
        {
            s << "[";
            for (size_t i = 0; i < xs.size(); ++i)
            {
                if (i)
                    s << ",";
                s << xs[i];
            }
            s << "]";
        };
        s << "{\"edges\":";
        ints(solver.edgesGp);
        s << ",\"weights\":";
        ints(solver.weightsGp);
        s << ",\"odds\":";
        ints(solver.oddsInComplementarySet);
        s << ",\"nearest\":[";
        for (int i = 0; i < q; ++i)
        {
            if (i)
                s << ",";
            s << solver.GpToInitialGraph.at(i + q);
        }
        s << "],\"parents\":[";
        for (int i = 0; i < q; ++i)
        {
            if (i)
                s << ",";
            ints(solver.shortestPaths.at(i));
        }
        s << "]}";
        evidence = s.str();
    }
#endif
};

template <class Physical>
static Result compute(int n, const vector<Edge> &edges, const vector<int> &probes,
                      vector<char> &failed, const vector<int> &fail, const vector<int> &restore,
                      bool initialization)
{
    auto begin = Clock::now();
    original_phase = OriginalTimings{};
    original_phase.begin = begin;
    Result out;
    Clock::time_point cleanup_begin;
    {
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
        vector<int> S(n, 0);
        for (int p : probes)
            S[p] = 1;
        Physical graph(n, edges);
        for (size_t id = 0; id < edges.size(); ++id)
        {
            if (next[id])
                out.failed_ids.push_back(id);
            else
            {
                graph.add(int(id));
                ++out.active_m;
            }
        }
        graph.check_connected();
        policy_deadline::set_phase(policy_deadline::solve);
        MDCPPWithSet solver;
        ++recomputations;
        graph.solve(solver, S);
        out.extra = solver.cost;
        out.q = int(solver.oddsInComplementarySet.size());
        out.closure_edges = int(solver.weightsGp.size());
        if (1LL * out.q * out.q != out.closure_edges)
            throw std::runtime_error("closure_size");
        out.optimization = original_elapsed(begin, Clock::now());
        policy_deadline::complete_optimization();
#ifdef DEBUG_CLOSURE
        out.capture(solver);
#endif
        policy_deadline::set_phase(policy_deadline::route);
        {
            OriginalTimer timer(original_phase.euler_ms);
            Euler walks(n);
            graph.append_augmented(walks, solver);
            out.routes = walks.extract(S);
            if (out.routes.length != out.active_m + out.extra)
                throw std::runtime_error("route_length_mismatch");
        }
        policy_deadline::set_phase(policy_deadline::cleanup);
        cleanup_begin = Clock::now();
        failed.swap(next);
    }
    auto end = Clock::now();
    original_phase.cleanup_ms += original_elapsed(cleanup_begin, end);
    out.compute = original_elapsed(begin, end);
    return out;
}

static void identity(double &hard)
{
    if (!(std::cin >> request_id >> worker_generation >> expected_fhash >> hard))
        throw std::runtime_error("invalid_request_identity");
}
static void prefix(const char *policy, const char *type)
{
    std::cout << std::setprecision(15) << "{\"type\":\"" << type << "\",\"method\":\"" << policy
              << "\",\"policy_id\":\"" << policy << "\",\"status\":\"ok\",\"request_id\":\""
              << request_id << "\",\"worker_generation\":" << worker_generation
              << ",\"F_after_hash\":\"" << expected_fhash << "\"";
}
static void output(const Result &x, bool initialization, const char *policy, const char *branch)
{
    policy_deadline::set_phase(policy_deadline::output);
    const auto &t = original_phase;
    prefix(policy, initialization ? "initialization" : "event_result");
    std::cout << ",\"failed_count_before\":" << x.before
              << ",\"failed_count_after\":" << x.failed_ids.size() << ",\"extra_cost\":" << x.extra
              << ",\"total_length\":" << x.routes.length << ",\"objective\":" << x.routes.length
              << ",\"optimization_ms\":" << x.optimization << ",\"native_compute_ms\":" << x.compute
              << ",\"cleanup_ms\":" << t.cleanup_ms << ",\"state_reuse\":false,\"commit_branch\":\""
              << branch << "\",\"full_recompute_index\":" << recomputations << ",\"q\":" << x.q
              << ",\"closure_nodes\":" << 2 * x.q << ",\"closure_edges\":" << x.closure_edges
              << ",\"matching_called\":" << (x.q ? "true" : "false")
              << ",\"stages_ms\":{\"graph_prepare\":" << t.graph_prepare_ms
              << ",\"closure_envelope\":" << t.closure_envelope_ms
              << ",\"matching_build\":" << t.matching_build_ms << ",\"Solve\":" << t.solve_ms
              << ",\"augmentation_decode\":" << t.augmentation_ms + t.matching_decode_ms
              << ",\"Euler\":" << t.euler_ms << ",\"cleanup\":" << t.cleanup_ms << "}";
#ifdef DEBUG_CLOSURE
    std::cout << ",\"debug_closure\":" << x.evidence;
#endif
    std::cout << ",\"failed_ids\":[";
    for (size_t i = 0; i < x.failed_ids.size(); ++i)
    {
        if (i)
            std::cout << ',';
        std::cout << x.failed_ids[i];
    }
    std::cout << "],\"paths\":[";
    for (size_t i = 0; i < x.routes.paths.size(); ++i)
    {
        if (i)
            std::cout << ',';
        std::cout << '[';
        const auto &p = x.routes.paths[i];
        for (size_t j = 0; j < p.size(); ++j)
        {
            if (j)
                std::cout << ',';
            std::cout << p[j];
        }
        std::cout << ']';
    }
    std::cout << "]}\n" << std::flush;
}
template <class Physical> int run(int argc, char **argv, const char *policy, const char *branch)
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
            std::cout << "{\"type\":\"ready\",\"protocol\":\"pd-v1\",\"policy_id\":\"" << policy
                      << "\"}\n"
                      << std::flush;
        std::string command;
        double hard;
        int n, m, k, nf;
        if (!(std::cin >> command) || command != "INIT")
            throw std::runtime_error("expected_INIT");
        identity(hard);
        if (!(std::cin >> n >> m >> k >> nf) || n <= 0 || m < 0 || k <= 0 || k > n || nf != 0)
            throw std::runtime_error("invalid_graph_header");
        vector<Edge> edges(m);
        vector<int> probes(k);
        vector<char> failed(m, 0);
        {
            SimpleEdges unique;
            vector<char> is_probe(n, 0);
            for (auto &e : edges)
            {
                if (!(std::cin >> e.first >> e.second))
                    throw std::runtime_error("invalid_edge");
                unique.insert(e.first, e.second, n);
            }
            for (int &p : probes)
            {
                if (!(std::cin >> p) || p < 0 || p >= n || is_probe[p])
                    throw std::runtime_error("invalid_probe");
                is_probe[p] = 1;
            }
        }
        policy_deadline::start(request_id, worker_generation, expected_fhash, hard, -1);
        output(compute<Physical>(n, edges, probes, failed, {}, {}, true), true, policy, branch);
        policy_deadline::stop();
        while (std::cin >> command)
        {
            identity(hard);
            policy_deadline::start(request_id, worker_generation, expected_fhash, hard, -1);
            if (command == "CLOSE")
            {
                policy_deadline::set_phase(policy_deadline::cleanup);
                auto begin = Clock::now();
                vector<Edge>().swap(edges);
                vector<int>().swap(probes);
                vector<char>().swap(failed);
                double elapsed = original_elapsed(begin, Clock::now());
                prefix(policy, "cleanup");
                std::cout << ",\"cleanup_ms\":" << elapsed << "}\n" << std::flush;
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
            output(compute<Physical>(n, edges, probes, failed, fail, restore, false), false, policy,
                   branch);
            policy_deadline::stop();
        }
        throw std::runtime_error("unexpected_EOF");
    }
    catch (const std::exception &e)
    {
        policy_deadline::stop();
        std::cerr << e.what() << '\n';
        return 3;
    }
}
} // namespace full
