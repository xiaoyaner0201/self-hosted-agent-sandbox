/* LD_PRELOAD for dpkg inside a capability-less root sandbox: chown-family EPERM -> success (owner stays root). */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <sys/types.h>
#include <unistd.h>
#include <fcntl.h>
#define WRAP(name, proto, args) \
  int name proto { static int (*real) proto; if (!real) real = dlsym(RTLD_NEXT, #name); \
    int r = real args; if (r != 0 && errno == EPERM) { errno = 0; return 0; } return r; }
WRAP(chown, (const char *p, uid_t u, gid_t g), (p, u, g))
WRAP(lchown, (const char *p, uid_t u, gid_t g), (p, u, g))
WRAP(fchown, (int fd, uid_t u, gid_t g), (fd, u, g))
WRAP(fchownat, (int d, const char *p, uid_t u, gid_t g, int f), (d, p, u, g, f))
