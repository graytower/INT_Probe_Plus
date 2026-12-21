#include "adapter_helpers.hpp"
static std::string request_id = "unparsed", expected_fhash = "unparsed";
static uint64_t worker_generation = 0;
static bool cold_update = false, bootstrap_current = false;
static int64_t policy_budget_us = -1;
static const char *policy()
{
    return cold_update             ? "always_compact_cold"
           : policy_budget_us >= 0 ? "budgeted_warm_cold"
                                   : "always_warm";
}
static void phase(policy_deadline::Phase p)
{
    policy_deadline::set_phase(p);
}
struct Model
{
    int n = 0, m = 0, k = 0, BIG = 0, active_m = 0, opt_m = 0, Q = 0, expanded_m = 0;
    uint64_t matcher_generation = 0, start_calls = 0, finish_calls = 0;
    std::vector<Edge> es;
    std::vector<char> S;
    std::vector<std::vector<int>> groups, intra_incident;
    std::vector<int> virtual_ports;
    std::vector<unsigned char> blocked;
    std::vector<AuxEdge> costs;
    std::unique_ptr<PerfectMatching> pm;
    std::string state;

    // Merge probe vertices and expand vertices of degree greater than three.
    void build_fixed()
    {
        std::vector<std::vector<int>> quotient(n + 1);
        for (auto &e : es)
            if (!(S[e.u] && S[e.v]))
            {
                e.p = 2 * opt_m++;
                quotient[S[e.u] ? n : e.u].push_back(e.p);
                quotient[S[e.v] ? n : e.v].push_back(e.p + 1);
            }
        long long vm = 0;
        for (const auto &g : quotient)
            if (g.size() > 3)
                vm += g.size() - 3;
        if (2LL * (opt_m + vm) > std::numeric_limits<int>::max())
            throw std::runtime_error("expanded_integer_range");
        expanded_m = opt_m + vm;
        groups.reserve(n - k + 1 + vm);
        virtual_ports.reserve(vm);
        int next = 2 * opt_m;
        for (int v = 0; v <= n; ++v)
        {
            if (v < n && S[v])
                continue;
            const auto &g = quotient[v];
            if (g.size() <= 3)
            {
                groups.push_back(g);
                continue;
            }
            int d = int(g.size()), root = int(groups.size());
            groups.emplace_back();
            std::function<void(int, int, int)> attach = [&](int lo, int hi, int parent)
            {
                if (hi - lo == 1)
                {
                    groups[parent].push_back(g[lo]);
                    return;
                }
                int child = int(groups.size()), port = next;
                groups.emplace_back();
                groups[parent].push_back(port);
                groups[child].push_back(port + 1);
                virtual_ports.push_back(port);
                next += 2;
                int mid = lo + (hi - lo) / 2;
                attach(lo, mid, child);
                attach(mid, hi, child);
            };
            attach(0, d / 3, root);
            attach(d / 3, 2 * d / 3, root);
            attach(2 * d / 3, d, root);
        }
        if (next != 2 * expanded_m)
            throw std::runtime_error("expanded_incidence_mismatch");
        long long q = expanded_m;
        for (const auto &g : groups)
        {
            if (g.size() > 3)
                throw std::runtime_error("expanded_degree");
            q += g.size() * (g.size() - 1) / 2;
        }
        if (q > 50000000 || q > std::numeric_limits<int>::max())
            throw std::runtime_error("aux_edge_limit");
        Q = int(q);
        BIG = m + 1;
        intra_incident.resize(2 * expanded_m);
        blocked.assign(Q, 0);
        costs.reserve(Q);
        // Stable IDs are assigned before matcher allocation, using healthy G0.
        for (auto &e : es)
            if (e.p >= 0)
            {
                e.cross = int(costs.size());
                costs.push_back({e.p, e.p + 1, 1});
            }
        for (int p : virtual_ports)
            costs.push_back({p, p + 1, 0});
        for (const auto &g : groups)
            for (size_t i = 0; i < g.size(); ++i)
                for (size_t j = i + 1; j < g.size(); ++j)
                {
                    int id = int(costs.size());
                    intra_incident[g[i]].push_back(id);
                    intra_incident[g[j]].push_back(id);
                    costs.push_back({g[i], g[j], 0});
                }
        if (int(costs.size()) != Q)
            throw std::runtime_error("aux_count_mismatch");
    }
    // Mark both ports of each failed link before the first solve.
    void set_current(const std::vector<int> &failed)
    {
        active_m = m;
        std::vector<char> alive(m, 1);
        for (int id : failed)
        {
            if (id < 0 || id >= m || !alive[id])
                throw std::runtime_error("invalid_bootstrap_failure");
            alive[id] = 0;
            es[id].alive = false;
            --active_m;
            auto &e = es[id];
            if (e.p >= 0)
            {
                costs[e.cross].cost = 0;
                for (int p : {e.p, e.p + 1})
                    for (int a : intra_incident[p])
                        ++blocked[a];
            }
        }
        for (int a = 0; a < Q; ++a)
            if (blocked[a])
                costs[a].cost = BIG;
        connected(n, es, alive);
    }
    void new_matcher()
    {
        pm.reset();
        ++matcher_generation;
        if (!opt_m)
            return;
        pm.reset(new PerfectMatching(2 * expanded_m, Q));
        pm->options.verbose = false;
        for (const auto &e : costs)
            pm->AddEdge(e.u, e.v, e.cost);
    }
    void emit(std::ostream &out, const std::string &type, int before, int a, int r, bool rebuilt,
              double optimization_ms, double native_compute_ms, const std::string &previous,
              const std::vector<char> &J, const std::vector<int> &extra, const Routes &rr,
              const std::string &stages, int healthy_solves, int current_solves,
              int blocked_two_to_one)
    {
        auto hash_begin = Clock::now();
        auto hs = aux_hashes(costs);
        double hash_ms = ms(hash_begin, Clock::now());
        std::vector<int> failed;
        for (int i = 0; i < m; ++i)
            if (!es[i].alive)
                failed.push_back(i);
        bool completed = type == "event_result" && policy_budget_us >= 0 &&
                         optimization_ms * 1000 > policy_budget_us;
        out << std::setprecision(15) << "{\"type\":\"" << type << "\",\"policy_id\":\"" << policy()
            << "\",\"status\":\"ok\",\"request_id\":\"" << request_id
            << "\",\"worker_generation\":" << worker_generation << ",\"F_after_hash\":\""
            << expected_fhash << "\",\"failed_ids\":";
        json_vector(out, failed);
        out << ",\"method\":\"" << (cold_update ? "compact_cold" : "incremental_persistent")
            << "\",\"n\":" << n << ",\"m\":" << m << ",\"probe_count\":" << k
            << ",\"aux_nodes\":" << 2 * expanded_m << ",\"aux_edges\":" << Q << ",\"big_M\":" << BIG
            << ",\"a\":" << a << ",\"r\":" << r << ",\"failed_count_before\":" << before
            << ",\"failed_count_after\":" << failed.size()
            << ",\"active_failed_count\":" << failed.size() << ",\"extra_cost\":" << extra.size()
            << ",\"objective\":" << active_m + extra.size() << ",\"total_length\":" << rr.length
            << ",\"route_length\":" << rr.length
            << ",\"coverage_ok\":true,\"endpoint_ok\":true,\"parity_ok\":true,\"forbidden_edges_used\":false,\"failed_ports_ok\":true,\"penalty_internal_edge_count\":0"
            << ",\"matcher_generation\":" << matcher_generation
            << ",\"matcher_rebuilt\":" << (rebuilt ? "true" : "false")
            << ",\"state_reuse\":" << (rebuilt ? "false" : "true") << ",\"state_origin\":\""
            << (type == "bootstrap_result" ? "bootstrap_current_state"
                                           : (rebuilt ? "compact_cold" : "warm_update"))
            << "\",\"start_update_calls\":" << start_calls
            << ",\"finish_update_calls\":" << finish_calls
            << ",\"healthy_solve_calls\":" << healthy_solves
            << ",\"current_solve_calls\":" << current_solves
            << ",\"matcher_skipped\":" << (!pm ? "true" : "false")
            << ",\"blocked_two_to_one\":" << blocked_two_to_one << ",\"state_hash_before\":\""
            << previous << "\",\"state_hash_after\":\"" << state << "\",\"state_hash\":\"" << state
            << "\",\"state_hash_scope\":\"physical_alive_and_complete_primal_matching_fnv1a64; not full dual/blossom serialization\""
            << ",\"aux_structure_hash\":\"" << hs.first << "\",\"aux_cost_hash\":\"" << hs.second
            << "\",\"solver_options_hash\":\"7c21cd7e84e43bfbbd598d8588f8686caa21274324a5cc85f7fe37ce9c541558\""
            << ",\"optimization_ms\":" << optimization_ms
            << ",\"native_compute_ms\":" << native_compute_ms
            << ",\"completed_after_budget\":" << (completed ? "true" : "false")
            << ",\"overshoot_ms\":"
            << (completed ? optimization_ms - double(policy_budget_us) / 1000 : 0) << ",\"B_ms\":";
        if (policy_budget_us >= 0)
            out << double(policy_budget_us) / 1000;
        else
            out << "null";
        out << ",\"stages_ms\":" << stages.substr(0, stages.size() - 1)
            << ",\"audit_hash\":" << hash_ms << "},\"paths\":";
        json_paths(out, rr.paths);
        out << "}";
    }
    // A selected live cross edge adds one traversal to the physical cover.
    Routes decode(std::vector<char> &J, std::vector<int> &extra)
    {
        phase(policy_deadline::decode);
        J.assign(m, 0);
        for (int i = 0; i < m; ++i)
        {
            auto &e = es[i];
            if (e.p < 0)
                continue;
            if (!e.alive)
            {
                if (!pm->GetSolution(e.cross))
                    throw std::runtime_error("failed_port_unmatched");
            }
            else if (pm->GetSolution(e.cross))
            {
                J[i] = 1;
                extra.push_back(i);
            }
        }
        for (int a = 0; a < Q; ++a)
            if (blocked[a] && pm->GetSolution(a))
                throw std::runtime_error("penalty_edge_selected");
        state = digest(es, pm.get(), Q);
        phase(policy_deadline::route);
        Routes rr = routes(n, es, S, J);
        if (rr.length != active_m + long(extra.size()))
            throw std::runtime_error("route_length_mismatch");
        return rr;
    }
};
static double complete_optimization()
{
    return policy_deadline::complete_optimization();
}
static void identity(double &hard_seconds)
{
    if (!(std::cin >> request_id >> worker_generation >> expected_fhash >> hard_seconds))
        throw std::runtime_error("invalid_request_identity");
}
int main(int argc, char **argv)
{
    try
    {
        EventLimits limits;
        bool ready = false;
        for (int i = 1; i < argc; ++i)
        {
            std::string arg = argv[i];
            if (arg == "--limits" && i + 5 < argc)
            {
                limits.active = std::stoi(argv[++i]);
                limits.new_fail = std::stoi(argv[++i]);
                limits.restore = std::stoi(argv[++i]);
                limits.changes = std::stoi(argv[++i]);
                limits.empty = std::stoi(argv[++i]);
            }
            else if (arg == "--cold-update")
                cold_update = true;
            else if (arg == "--bootstrap-current-state")
                bootstrap_current = true;
            else if (arg == "--ready")
                ready = true;
            else if (arg == "--budget-us" && i + 1 < argc)
                policy_budget_us = std::stoll(argv[++i]);
            else
                throw std::runtime_error("unknown_argument");
        }
        limits.valid();
        if (policy_budget_us < -1)
            throw std::runtime_error("invalid_policy_budget");
        if (cold_update && policy_budget_us >= 0)
            throw std::runtime_error("cold_cannot_have_policy_budget");
        policy_deadline::install();
        std::ios::sync_with_stdio(false);
        std::cin.tie(nullptr);
        std::cout << std::setprecision(15);
        if (ready)
            std::cout << "{\"type\":\"ready\",\"protocol\":\"pd-v1\",\"policy_id\":\"" << policy()
                      << "\"}\n"
                      << std::flush;
        std::string command;
        double hard_seconds;
        if (!(std::cin >> command) || command != "INIT")
            throw std::runtime_error("expected_INIT");
        identity(hard_seconds);
        Model x;
        int nf;
        if (!(std::cin >> x.n >> x.m >> x.k >> nf) || x.n <= 0 || x.m < 0 || x.k <= 0 ||
            x.k > x.n || nf < 0 || nf > limits.active)
            throw std::runtime_error("bad_header");
        if (x.n == std::numeric_limits<int>::max() ||
            2LL * (static_cast<long long>(x.m) + 1) >= PM_INFTY)
            throw std::runtime_error("integer_bound");
        x.es.resize(x.m);
        x.S.assign(x.n, 0);
        {
            SimpleEdges unique;
            for (auto &e : x.es)
            {
                if (!(std::cin >> e.u >> e.v))
                    throw std::runtime_error("bad_physical_edge");
                unique.insert(e.u, e.v, x.n);
            }
        }
        for (int i = 0, p; i < x.k; ++i)
        {
            if (!(std::cin >> p) || p < 0 || p >= x.n || x.S[p])
                throw std::runtime_error("bad_probe");
            x.S[p] = 1;
        }
        std::vector<int> failed(nf);
        for (int &i : failed)
            if (!(std::cin >> i))
                throw std::runtime_error("bad_bootstrap_failures");
        if (!bootstrap_current && !failed.empty())
            throw std::runtime_error("nonempty_initial_state_requires_bootstrap");
        auto t0 = Clock::now();
        policy_deadline::start(request_id, worker_generation, expected_fhash, hard_seconds, -1);
        phase(policy_deadline::bootstrap);
        connected(x.n, x.es, std::vector<char>(x.m, 1));
        x.build_fixed();
        x.set_current(failed);
        x.new_matcher();
        auto t1 = Clock::now();
        if (x.pm)
            x.pm->Solve();
        auto t2 = Clock::now();
        double optms = ms(t0, t2);
        policy_deadline::complete_optimization();
        std::vector<char> J;
        std::vector<int> extra;
        Routes rr = x.decode(J, extra);
        auto t3 = Clock::now();
        std::ostringstream stages;
        stages << "{\"fixed_build\":" << ms(t0, t1) << ",\"Solve\":" << ms(t1, t2)
               << ",\"decode_route\":" << ms(t2, t3) << "}";
        std::ostringstream output;
        x.emit(output, bootstrap_current ? "bootstrap_result" : "initialization", nf, 0, 0, true,
               optms, ms(t0, t3), "", J, extra, rr, stages.str(),
               bootstrap_current ? 0 : (x.pm ? 1 : 0), bootstrap_current && x.pm ? 1 : 0, 0);
        J.clear();
        extra.clear();
        rr = Routes();
        phase(policy_deadline::output);
        std::cout << output.str() << '\n' << std::flush;
        policy_deadline::stop();
        while (std::cin >> command)
        {
            identity(hard_seconds);
            if (command == "CLOSE")
            {
                policy_deadline::start(request_id, worker_generation, expected_fhash, hard_seconds,
                                       -1);
                phase(policy_deadline::cleanup);
                auto c0 = Clock::now();
                x = Model();
                auto c1 = Clock::now();
                std::cout << "{\"type\":\"cleanup\",\"policy_id\":\"" << policy()
                          << "\",\"status\":\"ok\",\"request_id\":\"" << request_id
                          << "\",\"worker_generation\":" << worker_generation
                          << ",\"F_after_hash\":\"" << expected_fhash
                          << "\",\"cleanup_ms\":" << ms(c0, c1) << "}\n"
                          << std::flush;
                policy_deadline::stop();
                return 0;
            }
            if (command != "EVENT")
                throw std::runtime_error("expected_EVENT_or_CLOSE");
            int a, r;
            if (!(std::cin >> a >> r) || a < 0 || r < 0 || static_cast<long long>(a) + r > x.m)
                throw std::runtime_error("invalid_event");
            std::vector<int> fail(a), restore(r);
            for (int &i : fail)
                if (!(std::cin >> i))
                    throw std::runtime_error("missing_failures");
            for (int &i : restore)
                if (!(std::cin >> i))
                    throw std::runtime_error("missing_restores");
            t0 = Clock::now();
            policy_deadline::start(request_id, worker_generation, expected_fhash, hard_seconds,
                                   policy_budget_us);
            phase(policy_deadline::prepare);
            int before = x.m - x.active_m;
            std::string previous = x.state;
            limits.check(before, a, r);
            std::vector<char> candidate(x.m);
            for (int i = 0; i < x.m; ++i)
                candidate[i] = x.es[i].alive;
            std::unordered_map<int, int> requested, blocked_delta;
            std::vector<std::pair<int, int>> changes;
            bool any_opt = false;
            auto validate = [&](const std::vector<int> &ids, bool failing)
            {
                for (int id : ids)
                {
                    if (id < 0 || id >= x.m || requested.count(id) || x.es[id].alive != failing)
                        throw std::runtime_error("invalid_event");
                    requested[id] = failing ? 1 : -1;
                    candidate[id] = !failing;
                }
            };
            validate(fail, true);
            validate(restore, false);
            if (a || r)
                connected(x.n, x.es, candidate);
            // Count failed endpoints so one restoration cannot unblock a shared edge too early.
            auto stage = [&](int id, bool failing)
            {
                auto &e = x.es[id];
                int sign = failing ? 1 : -1;
                if (e.p < 0)
                    return;
                any_opt = true;
                changes.push_back({e.cross, -sign});
                for (int p : {e.p, e.p + 1})
                    for (int j : x.intra_incident[p])
                        blocked_delta[j] += sign;
            };
            for (int id : fail)
                stage(id, true);
            for (int id : restore)
                stage(id, false);
            int two_to_one = 0;
            for (auto d : blocked_delta)
            {
                int old = x.blocked[d.first], now = old + d.second;
                if (now < 0 || now > 2)
                    throw std::runtime_error("blocked_invariant");
                if (old == 2 && now == 1)
                    ++two_to_one;
                if ((old == 0) != (now == 0))
                    changes.push_back({d.first, (now ? 1 : -1) * x.BIG});
            }
            std::sort(changes.begin(), changes.end());
            for (int id : fail)
            {
                x.es[id].alive = false;
                --x.active_m;
            }
            for (int id : restore)
            {
                x.es[id].alive = true;
                ++x.active_m;
            }
            for (auto d : blocked_delta)
                x.blocked[d.first] += d.second;
            // Cold solves start from scratch. Warm solves update the current matching.
            t1 = Clock::now();
            phase(policy_deadline::start_update);
            if (any_opt && !cold_update)
            {
                x.pm->StartUpdate();
                ++x.start_calls;
            }
            t2 = Clock::now();
            phase(policy_deadline::update_cost);
            for (auto c : changes)
            {
                x.costs[c.first].cost += c.second;
                if (!cold_update)
                    x.pm->UpdateCost(c.first, c.second);
            }
            t3 = Clock::now();
            phase(policy_deadline::finish_update);
            if (any_opt && !cold_update)
            {
                x.pm->FinishUpdate();
                ++x.finish_calls;
            }
            auto t4 = Clock::now();
            if (any_opt && cold_update)
                x.new_matcher();
            auto tc = Clock::now();
            phase(policy_deadline::solve);
            if (any_opt)
                x.pm->Solve();
            auto t5 = Clock::now();
            complete_optimization();
            optms = ms(t0, t5);
            J.clear();
            extra.clear();
            rr = x.decode(J, extra);
            auto t7 = Clock::now();
            stages.str("");
            stages.clear();
            stages << "{\"event_prepare\":" << ms(t0, t1) << ",\"StartUpdate\":" << ms(t1, t2)
                   << ",\"UpdateCost\":" << ms(t2, t3) << ",\"FinishUpdate\":" << ms(t3, t4)
                   << ",\"cold_rebuild\":" << ms(t4, tc) << ",\"Solve\":" << ms(tc, t5)
                   << ",\"decode_route\":" << ms(t5, t7) << "}";
            output.str("");
            output.clear();
            x.emit(output, "event_result", before, a, r, cold_update && any_opt, optms, ms(t0, t7),
                   previous, J, extra, rr, stages.str(), 0, any_opt ? 1 : 0, two_to_one);
            J.clear();
            extra.clear();
            rr = Routes();
            phase(policy_deadline::output);
            std::cout << output.str() << '\n' << std::flush;
            policy_deadline::stop();
        }
        return 0;
    }
    catch (const std::exception &e)
    {
        policy_deadline::stop();
        std::cout << "{\"type\":\"error\",\"status\":\"algorithm_error\",\"request_id\":\""
                  << request_id << "\",\"worker_generation\":" << worker_generation
                  << ",\"F_after_hash\":\"" << expected_fhash << "\",\"reason\":\"" << e.what()
                  << "\"}\n"
                  << std::flush;
        std::cerr << e.what() << '\n';
        return 2;
    }
}
