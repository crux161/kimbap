// Print a marker with CLOCK_BOOTTIME and optional tab-separated fields, so
// /init, KVM readiness and crosvm launch share the probe's clock.
#include <stdio.h>
#include <time.h>

int main(int argc, char **argv)
{
    struct timespec now;
    if (argc < 2) {
        fprintf(stderr, "usage: kimbap-stamp MARKER [FIELD...]\n");
        return 2;
    }
    clock_gettime(CLOCK_BOOTTIME, &now);
    printf("%s\t%.6f", argv[1], (double)now.tv_sec + (double)now.tv_nsec / 1e9);
    for (int i = 2; i < argc; i++)
        printf("\t%s", argv[i]);
    printf("\n");
    return fflush(stdout) == 0 ? 0 : 1;
}
