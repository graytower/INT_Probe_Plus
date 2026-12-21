#pragma once
#include <stdexcept>
#include <istream>
struct EventLimits
{
    int active = -1, new_fail = -1, restore = -1, changes = -1, empty = -1;
    void valid() const
    {
        if (active < 0 || new_fail < 0 || restore < 0 || changes < 0 || (empty != 0 && empty != 1))
            throw std::runtime_error("missing_or_invalid_limits");
    }
    void read(std::istream &i)
    {
        if (!(i >> active >> new_fail >> restore >> changes >> empty))
            throw std::runtime_error("missing_limits");
        valid();
    }
    void check(int before, int a, int r) const
    {
        valid();
        if (before > active || a > new_fail || r > restore || a + r > changes ||
            before + a - r > active || before + a - r < 0 || (!empty && a + r == 0))
            throw std::runtime_error("invalid_event");
    }
};
