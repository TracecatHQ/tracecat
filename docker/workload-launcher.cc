#include <cerrno>
#include <charconv>
#include <cstdint>
#include <cstdlib>
#include <limits>
#include <optional>
#include <string_view>

#include <sys/resource.h>
#include <unistd.h>

// Authoritative in-jail workload launcher for Tracecat nsjail sandboxes.
//
// Replaces the throwaway Python launcher (.tracecat-workload-launcher.py) so
// every sandboxed invocation avoids starting a second Python interpreter just
// to apply RLIMIT_NPROC and emit the workload-started proof marker.
//
// Security contract (matching the Python launcher it replaces):
//   * runs as a native binary before Python starts, so nothing on PYTHONPATH,
//     HOME user-site, or site-packages can execute before the cap is active;
//   * parses TRACECAT__SANDBOX_RLIMIT_NPROC strictly as a positive integer and
//     lowers RLIMIT_NPROC (soft & hard) unless a stricter finite hard cap is
//     already in place;
//   * exits with 0xFF (255) WITHOUT writing the start marker on any invalid
//     arguments, malformed/unenforceable cap, marker write failure, or execv
//     failure so the host classifies launch failures as INFRASTRUCTURE_FAILURE;
//   * writes the exact binary marker "\0tracecat-workload-started\0" to fd 2
//     immediately before execv(2) of the fixed Python interpreter.

#ifndef TRACECAT_WORKLOAD_PYTHON_PATH
#define TRACECAT_WORKLOAD_PYTHON_PATH "/usr/local/bin/python3"
#endif

namespace {

constexpr int kLaunchFailureExitCode = 0xFF;
constexpr char kNprocEnvVar[] = "TRACECAT__SANDBOX_RLIMIT_NPROC";
constexpr char kPythonPath[] = TRACECAT_WORKLOAD_PYTHON_PATH;
constexpr char kWorkloadStartedMarker[] = "\0tracecat-workload-started\0";
constexpr std::size_t kWorkloadStartedMarkerSize =
    sizeof(kWorkloadStartedMarker) - 1;

std::optional<rlim_t> parse_positive_rlim(std::string_view raw) {
    if (raw.empty()) {
        return std::nullopt;
    }
    std::uint64_t parsed = 0;
    const char* begin = raw.data();
    const char* end = raw.data() + raw.size();
    const auto [ptr, ec] = std::from_chars(begin, end, parsed);
    if (ec != std::errc{} || ptr != end || parsed == 0) {
        return std::nullopt;
    }
    if (parsed > static_cast<std::uint64_t>(std::numeric_limits<rlim_t>::max())) {
        return std::nullopt;
    }
    const auto limit = static_cast<rlim_t>(parsed);
    if (limit == RLIM_INFINITY) {
        return std::nullopt;
    }
    return limit;
}

bool enforce_nproc_limit() {
    const char* raw = std::getenv(kNprocEnvVar);
    if (raw == nullptr || raw[0] == '\0') {
        return true;
    }

    const std::optional<rlim_t> parsed = parse_positive_rlim(raw);
    if (!parsed.has_value()) {
        return false;
    }
    const rlim_t limit = parsed.value();

    struct rlimit current {};
    if (::getrlimit(RLIMIT_NPROC, &current) != 0) {
        return false;
    }

    // Preserve a stricter finite hard cap already inherited from the parent.
    const bool already_capped =
        current.rlim_max != RLIM_INFINITY &&
        current.rlim_max > 0 &&
        current.rlim_max <= limit;
    if (!already_capped) {
        const struct rlimit target {
            .rlim_cur = limit,
            .rlim_max = limit,
        };
        if (::setrlimit(RLIMIT_NPROC, &target) != 0) {
            return false;
        }
    }
    return true;
}

bool write_all(int fd, const char* data, std::size_t size) {
    std::size_t written = 0;
    while (written < size) {
        const ssize_t rc = ::write(fd, data + written, size - written);
        if (rc < 0) {
            if (errno == EINTR) {
                continue;
            }
            return false;
        }
        if (rc == 0) {
            return false;
        }
        written += static_cast<std::size_t>(rc);
    }
    return true;
}

}  // namespace

int main(int argc, char* argv[]) {
    if (argc != 2 || argv[1] == nullptr || argv[1][0] == '\0') {
        ::_exit(kLaunchFailureExitCode);
    }

    if (!enforce_nproc_limit()) {
        ::_exit(kLaunchFailureExitCode);
    }

    if (!write_all(STDERR_FILENO, kWorkloadStartedMarker,
                   kWorkloadStartedMarkerSize)) {
        ::_exit(kLaunchFailureExitCode);
    }

    char* const exec_argv[] = {
        const_cast<char*>(kPythonPath),
        argv[1],
        nullptr,
    };
    ::execv(kPythonPath, exec_argv);
    ::_exit(kLaunchFailureExitCode);
}
