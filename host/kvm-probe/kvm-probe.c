// Phase 1 KVM readiness probe: open /dev/kvm, check the API version, create a
// VM and one vCPU, and run a real-mode guest to a known I/O exit and HLT.
// Every outcome prints one KIMBAP_KVM_* marker and the process stays bounded.
#include <errno.h>
#include <fcntl.h>
#include <linux/kvm.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#define GUEST_BASE 0x1000
#define GUEST_SIZE 0x1000
#define PROBE_PORT 0x10
#define PROBE_BYTE 0x4b

// mov al, PROBE_BYTE; out PROBE_PORT, al; hlt
static const uint8_t guest_code[] = {0xb0, PROBE_BYTE, 0xe6, PROBE_PORT, 0xf4};

static double boottime(void)
{
    struct timespec now;
    clock_gettime(CLOCK_BOOTTIME, &now);
    return (double)now.tv_sec + (double)now.tv_nsec / 1e9;
}

static void mark(const char *marker)
{
    printf("%s\t%.6f\n", marker, boottime());
    fflush(stdout);
}

static int fail(const char *step, const char *format, ...)
{
    int saved = errno;
    va_list args;
    printf("KIMBAP_KVM_FAILED\t%.6f\t%s\t", boottime(), step);
    va_start(args, format);
    vprintf(format, args);
    va_end(args);
    if (saved)
        printf(" (%s)", strerror(saved));
    printf("\n");
    fflush(stdout);
    return 1;
}

static void timed_out(int signal)
{
    static const char message[] = "KIMBAP_KVM_FAILED\t-\ttimeout\tprobe exceeded 5 s\n";
    (void)signal;
    write(STDOUT_FILENO, message, sizeof message - 1);
    _exit(124);
}

int main(void)
{
    signal(SIGALRM, timed_out);
    alarm(5);
    mark("KIMBAP_KVM_PROBE_START");

    int kvm = open("/dev/kvm", O_RDWR | O_CLOEXEC);
    if (kvm < 0)
        return fail("open", "/dev/kvm");
    errno = 0;
    int api = ioctl(kvm, KVM_GET_API_VERSION, 0);
    if (api != KVM_API_VERSION)
        return fail("api-version", "got %d, expected %d", api, KVM_API_VERSION);
    errno = 0;
    if (ioctl(kvm, KVM_CHECK_EXTENSION, KVM_CAP_USER_MEMORY) <= 0)
        return fail("capability", "KVM_CAP_USER_MEMORY missing");

    int vm = ioctl(kvm, KVM_CREATE_VM, 0);
    if (vm < 0)
        return fail("create-vm", "KVM_CREATE_VM");
    void *memory = mmap(NULL, GUEST_SIZE, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    if (memory == MAP_FAILED)
        return fail("guest-memory", "mmap");
    memcpy(memory, guest_code, sizeof guest_code);
    struct kvm_userspace_memory_region region = {
        .slot = 0,
        .guest_phys_addr = GUEST_BASE,
        .memory_size = GUEST_SIZE,
        .userspace_addr = (uintptr_t)memory,
    };
    if (ioctl(vm, KVM_SET_USER_MEMORY_REGION, &region) < 0)
        return fail("guest-memory", "KVM_SET_USER_MEMORY_REGION");

    int vcpu = ioctl(vm, KVM_CREATE_VCPU, 0);
    if (vcpu < 0)
        return fail("create-vcpu", "KVM_CREATE_VCPU");
    errno = 0;
    int run_size = ioctl(kvm, KVM_GET_VCPU_MMAP_SIZE, 0);
    if (run_size < (int)sizeof(struct kvm_run))
        return fail("create-vcpu", "KVM_GET_VCPU_MMAP_SIZE returned %d", run_size);
    struct kvm_run *run = mmap(NULL, run_size, PROT_READ | PROT_WRITE, MAP_SHARED, vcpu, 0);
    if (run == MAP_FAILED)
        return fail("create-vcpu", "mmap kvm_run");

    struct kvm_sregs sregs;
    if (ioctl(vcpu, KVM_GET_SREGS, &sregs) < 0)
        return fail("registers", "KVM_GET_SREGS");
    sregs.cs.base = 0;
    sregs.cs.selector = 0;
    if (ioctl(vcpu, KVM_SET_SREGS, &sregs) < 0)
        return fail("registers", "KVM_SET_SREGS");
    struct kvm_regs regs = {.rip = GUEST_BASE, .rflags = 0x2};
    if (ioctl(vcpu, KVM_SET_REGS, &regs) < 0)
        return fail("registers", "KVM_SET_REGS");
    mark("KIMBAP_KVM_VCPU_READY");

    errno = 0;
    if (ioctl(vcpu, KVM_RUN, 0) < 0)
        return fail("run", "first KVM_RUN");
    if (run->exit_reason != KVM_EXIT_IO || run->io.direction != KVM_EXIT_IO_OUT ||
        run->io.port != PROBE_PORT || run->io.size != 1 || run->io.count != 1)
        return fail("io-exit", "exit_reason %u port 0x%x size %u count %u",
                    run->exit_reason, run->io.port, run->io.size, run->io.count);
    uint8_t value = *((uint8_t *)run + run->io.data_offset);
    if (value != PROBE_BYTE)
        return fail("io-exit", "guest wrote 0x%02x, expected 0x%02x", value, PROBE_BYTE);
    mark("KIMBAP_KVM_IO_EXIT");

    errno = 0;
    if (ioctl(vcpu, KVM_RUN, 0) < 0)
        return fail("run", "second KVM_RUN");
    if (run->exit_reason != KVM_EXIT_HLT)
        return fail("hlt-exit", "exit_reason %u", run->exit_reason);
    mark("KIMBAP_KVM_READY");
    return 0;
}
