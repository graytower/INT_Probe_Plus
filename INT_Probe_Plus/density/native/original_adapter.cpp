// Rebuild the metric closure and compute a fresh matching for each event.
#include "full_runtime.hpp"

struct Matrix
{
    int n;
    const vector<Edge> &edges;
    vector<vector<int>> graph;
    Matrix(int n, const vector<Edge> &edges) : n(n), edges(edges), graph(n, vector<int>(n, 0)) {}
    void add(int id)
    {
        int u = edges[id].first, v = edges[id].second;
        graph[u][v] = graph[v][u] = 1;
    }
    void check_connected() const
    {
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
    }
    void solve(MDCPPWithSet &solver, const vector<int> &S) const
    {
        if (solver.solveMDCPP(graph, S) < 0)
            throw std::runtime_error("author_solveMDCPP_error");
    }
    void append_augmented(Euler &walks, const MDCPPWithSet &solver) const
    {
        for (int u = 0; u < n; ++u)
            for (int v = u + 1; v < n; ++v)
                for (int c = 0; c < solver.graph[u][v]; ++c)
                    walks.add(u, v);
    }
};
int main(int argc, char **argv)
{
    return full::run<Matrix>(argc, argv, "original_full_route_fixed", "original_full_recompute");
}
