#pragma once
// Interrupt the incremental attempt before decoding if it exceeds its time budget.
#include <cerrno>
#include <cmath>
#include <csignal>
#include <cstdint>
#include <cstring>
#include <stdexcept>
#include <string>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>
namespace policy_deadline
{
enum Phase
{
    prepare = 0,
    start_update,
    update_cost,
    finish_update,
    solve,
    decode,
    route,
    output,
    bootstrap,
    cleanup
};
enum Mode
{
    off = 0,
    hard = 1,
    policy = 2
};
static volatile sig_atomic_t mode = off, phase = prepare;
static timespec started;
static uint64_t hard_us = 0, policy_us = 0;
static char request[160] = {0}, fhash[160] = {0};
static uint64_t generation = 0;
inline const char *phase_name()
{
    switch (phase)
    {
    case prepare:
        return "prepare";
    case start_update:
        return "StartUpdate";
    case update_cost:
        return "UpdateCost";
    case finish_update:
        return "FinishUpdate";
    case solve:
        return "Solve";
    case decode:
        return "decode";
    case route:
        return "Euler_route";
    case output:
        return "output";
    case bootstrap:
        return "bootstrap";
    case cleanup:
        return "cleanup";
    default:
        return "unknown";
    }
}
inline void append(char *&p, const char *s)
{
    while (*s)
        *p++ = *s++;
}
inline void number(char *&p, uint64_t x)
{
    char d[32];
    unsigned n = 0;
    do
    {
        d[n++] = char('0' + x % 10);
        x /= 10;
    } while (x);
    while (n)
        *p++ = d[--n];
}
inline void millis(char *&p, uint64_t us)
{
    number(p, us / 1000);
    *p++ = '.';
    *p++ = char('0' + us / 100 % 10);
    *p++ = char('0' + us / 10 % 10);
    *p++ = char('0' + us % 10);
}
inline uint64_t elapsed_us()
{
    timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    int64_t ns =
        (int64_t(now.tv_sec) - started.tv_sec) * 1000000000LL + now.tv_nsec - started.tv_nsec;
    return ns > 0 ? uint64_t(ns / 1000) : 0;
}
inline void handler(int)
{
    sig_atomic_t active = mode;
    if (active == off)
        return;
    uint64_t elapsed = elapsed_us();
    char buf[2048];
    char *p = buf;
    append(p, "{\"type\":\"");
    append(p, active == policy ? "policy_budget_exhausted" : "hard_timeout");
    append(p, "\",\"status\":\"");
    append(p, active == policy ? "policy_budget_exhausted" : "hard_timeout");
    append(p, "\",\"request_id\":\"");
    append(p, request);
    append(p, "\",\"worker_generation\":");
    number(p, generation);
    append(p, ",\"F_after_hash\":\"");
    append(p, fhash);
    append(p, "\",\"elapsed_ms\":");
    millis(p, elapsed);
    append(p, ",\"limit_ms\":");
    millis(p, active == policy ? policy_us : hard_us);
    append(p, ",\"overshoot_ms\":");
    uint64_t limit = active == policy ? policy_us : hard_us;
    millis(p, elapsed > limit ? elapsed - limit : 0);
    append(p, ",\"phase\":\"");
    append(p, phase_name());
    append(p, "\"}\n");
    const char *data = buf;
    size_t left = size_t(p - buf);
    while (left)
    {
        ssize_t n = write(STDERR_FILENO, data, left);
        if (n > 0)
        {
            data += n;
            left -= size_t(n);
        }
        else if (errno != EINTR)
            break;
    }
    _exit(active == policy ? 125 : 124);
}
inline void install()
{
    struct sigaction a = {};
    a.sa_handler = handler;
    sigemptyset(&a.sa_mask);
    if (sigaction(SIGALRM, &a, nullptr))
        throw std::runtime_error("timer_install_failed");
}
inline void token(char *dst, const std::string &src)
{
    if (src.empty() || src.size() > 150)
        throw std::runtime_error("invalid_identity");
    for (char c : src)
        if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
              c == '-' || c == '_' || c == '.' || c == ':'))
            throw std::runtime_error("invalid_identity");
    std::memcpy(dst, src.c_str(), src.size() + 1);
}
inline sigset_t block()
{
    sigset_t s, old;
    sigemptyset(&s);
    sigaddset(&s, SIGALRM);
    if (sigprocmask(SIG_BLOCK, &s, &old))
        throw std::runtime_error("timer_block_failed");
    return old;
}
inline void drain()
{
    sigset_t s;
    sigemptyset(&s);
    sigaddset(&s, SIGALRM);
    timespec zero = {};
    while (sigtimedwait(&s, nullptr, &zero) >= 0)
    {
    };
}
inline void arm(uint64_t us)
{
    itimerval t = {};
    if (!us)
        us = 1;
    t.it_value.tv_sec = us / 1000000;
    t.it_value.tv_usec = us % 1000000;
    if (setitimer(ITIMER_REAL, &t, nullptr))
        throw std::runtime_error("timer_arm_failed");
}
inline void cancel()
{
    itimerval t = {};
    if (setitimer(ITIMER_REAL, &t, nullptr))
        throw std::runtime_error("timer_cancel_failed");
}
inline void start(const std::string &rid, uint64_t gen, const std::string &hash,
                  double hard_seconds, int64_t budget_us)
{
    if (!std::isfinite(hard_seconds) || hard_seconds <= 0 || hard_seconds > 120.001)
        throw std::runtime_error("invalid_hard_deadline");
    sigset_t old = block();
    mode = off;
    cancel();
    drain();
    token(request, rid);
    token(fhash, hash);
    generation = gen;
    hard_us = uint64_t(std::ceil(hard_seconds * 1000000));
    policy_us = budget_us >= 0 ? uint64_t(budget_us) : 0;
    clock_gettime(CLOCK_MONOTONIC, &started);
    phase = prepare;
    mode = budget_us >= 0 && uint64_t(budget_us) < hard_us ? policy : hard;
    arm(mode == policy ? policy_us : hard_us);
    sigprocmask(SIG_SETMASK, &old, nullptr);
}
inline double complete_optimization(bool test_pending = false, uint64_t test_delay_us = 0)
{
    sigset_t old = block();
    (void)test_pending;
    (void)test_delay_us;
    uint64_t elapsed = elapsed_us();
    mode = off;
    cancel();
    drain();
    mode = hard;
    phase = decode;
    arm(elapsed < hard_us ? hard_us - elapsed : 1);
    sigprocmask(SIG_SETMASK, &old, nullptr);
    return double(elapsed) / 1000;
}
inline void stop()
{
    sigset_t old = block();
    mode = off;
    cancel();
    drain();
    sigprocmask(SIG_SETMASK, &old, nullptr);
}
inline void set_phase(Phase value)
{
    phase = value;
}
} // namespace policy_deadline
