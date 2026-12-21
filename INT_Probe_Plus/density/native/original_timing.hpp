#pragma once
#include <chrono>
using OriginalClock = std::chrono::steady_clock;
inline double original_elapsed(OriginalClock::time_point a, OriginalClock::time_point b)
{
    return std::chrono::duration<double, std::milli>(b - a).count();
}
struct OriginalTimings
{
    OriginalClock::time_point begin;
    double graph_prepare_ms = 0, closure_envelope_ms = 0, euler_ms = 0;
    double matching_build_ms = 0, solve_ms = 0, matching_decode_ms = 0, augmentation_ms = 0,
           cleanup_ms = 0;
};
extern OriginalTimings original_phase;
struct OriginalTimer
{
    double &value;
    OriginalClock::time_point started;
    explicit OriginalTimer(double &target) : value(target), started(OriginalClock::now()) {}
    ~OriginalTimer()
    {
        value += original_elapsed(started, OriginalClock::now());
    }
};
