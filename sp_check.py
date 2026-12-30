"""
Check IRIS SystemPerformance or Caché pButtons

Extract useful details to create a performance report.
Validate common OS and IRIS/Caché configuration settings and show pass, fail
and suggested fixes.

"""
import re


def separate_int_and_text(input_string):
    match = re.match(r"(\d+)(\D+)", input_string)
    if match:
        num_part = int(match.group(1))  # Converts the numerical part to an integer
        text_part = match.group(2)
        return num_part, text_part
    else:
        return None, None


def shared_memory_estimate(
    global_buffers_mb,
    routine_buffers_mb,
    gmheap_in_mb,
    number_of_logical_cpus,
    jrnbufs_in_mb,
    MaxServerConn,
    MaxServers,
):
    # Shared memory size in MB =
    # [global buffers in MB] * 1.08 + [routine buffers in MB] * 1.02
    # + [gmheap in KB]/1024 + 2 * [number of logical CPUs] + [jrnbufs in MB] +
    # 2 * ( [MaxServerConn] + [MaxServers]) + 300 [overall fixed padding]

    overall_fixed_padding = 300

    total_shared_memory = (
        (global_buffers_mb * 1.08)
        + (routine_buffers_mb * 1.02)
        + gmheap_in_mb
        + (2 * number_of_logical_cpus)
        + jrnbufs_in_mb
        + (2 * (MaxServerConn + MaxServers))
        + overall_fixed_padding
    )

    return int(total_shared_memory)


_LSCPU_KEYS = {
    "CPU(s)": "lscpu cpus",
    "Thread(s) per core": "lscpu threads per core",
    "Core(s) per socket": "lscpu cores per socket",
    "Socket(s)": "lscpu sockets",
    "NUMA node(s)": "lscpu numa nodes",
}


def _new_cpuinfo_state():
    return {"processors": 0, "physical id": None, "sockets": set(), "cores": set()}


def _parse_cpu_line(line, sp_dict, cpuinfo):
    name, sep, value = line.partition(":")
    if not sep:
        return
    name = name.strip()
    value = value.strip()
    if name in _LSCPU_KEYS:
        if value.isdigit():
            sp_dict.setdefault(_LSCPU_KEYS[name], int(value))
    elif name == "Hypervisor vendor":
        sp_dict.setdefault("hypervisor vendor", value)
    elif name in ("Flags", "flags"):
        if "hypervisor" in value.split():
            sp_dict["hypervisor flag"] = True
    elif name == "processor":
        cpuinfo["processors"] += 1
    elif name == "physical id":
        cpuinfo["physical id"] = value
        cpuinfo["sockets"].add(value)
    elif name == "core id":
        cpuinfo["cores"].add((cpuinfo["physical id"], value))


def _finalise_cpu_topology(sp_dict, cpuinfo):
    lscpu_keys = ("lscpu sockets", "lscpu cores per socket", "lscpu threads per core")
    if all(k in sp_dict for k in lscpu_keys):
        sp_dict["cpu topology source"] = "lscpu"
    elif cpuinfo["processors"] and cpuinfo["sockets"] and cpuinfo["cores"]:
        sockets = len(cpuinfo["sockets"])
        cores = len(cpuinfo["cores"])
        sp_dict["lscpu sockets"] = sockets
        sp_dict["lscpu cores per socket"] = max(1, cores // sockets)
        sp_dict["lscpu threads per core"] = max(1, cpuinfo["processors"] // cores)
        sp_dict.setdefault("lscpu cpus", cpuinfo["processors"])
        sp_dict["cpu topology source"] = "/proc/cpuinfo"
    else:
        if "platform" not in sp_dict and sp_dict.get("hypervisor vendor"):
            sp_dict["platform"] = sp_dict["hypervisor vendor"]
        return

    if "hypervisor vendor" in sp_dict or sp_dict.get("hypervisor flag"):
        sp_dict["cpu host type"] = "virtual"
        if "platform" not in sp_dict and sp_dict.get("hypervisor vendor"):
            sp_dict["platform"] = sp_dict["hypervisor vendor"]
    else:
        sp_dict["cpu host type"] = "bare metal"
        sp_dict.setdefault("platform", "Bare metal")


def _strip_cpf_comment(line):
    """Remove a CPF comment. ";" starts a comment at the start of a line or after whitespace;
    a ";" inside a value (e.g. device strings like _";"_) is kept."""
    m = re.search(r"(^|\s);", line)
    if not m:
        return line
    return line[:m.start()].rstrip() + "\n"


# CPF [config] memlock bit flags
# https://docs.intersystems.com/irislatest/csp/docbook/DocBook.UI.Page.cls?KEY=RACS_memlock
MEMLOCK_LARGE_PAGES_DISABLED = 32
MEMLOCK_LARGE_PAGES_REQUIRED = 64
MEMLOCK_BACKOFF_DISABLED = 128
_MEMLOCK_FLAGS = {
    1: "LockSharedMemory",
    8: "LockTextSegment",
    MEMLOCK_LARGE_PAGES_DISABLED: "LargePagesDisabled",
    MEMLOCK_LARGE_PAGES_REQUIRED: "LargePagesRequired",
    MEMLOCK_BACKOFF_DISABLED: "BackoffDisabled",
}


def describe_memlock(value):
    """Decode memlock, e.g. 192 -> 'memlock=192 (LargePagesRequired + BackoffDisabled)'."""
    if value == 0:
        return "memlock=0 (default, no flags set)"
    names = [name for bit, name in _MEMLOCK_FLAGS.items() if value & bit]
    unknown = value & ~sum(_MEMLOCK_FLAGS)
    if unknown:
        names.append(f"undocumented bits {unknown}")
    return f"memlock={value} ({' + '.join(names)})"


def system_check(input_file):
    sp_dict = {}
    operating_system = ""
    cpf_section = False
    databases_section = False
    cpf_databases = []

    linux_info_available = False
    SS_info_available = False
    dev_mapper_section = True
    dev_mapper_counter = 0

    filesystem_info_available = False
    filesystem_section = True
    filesystem_counter = 0

    shared_memory_available = False
    shared_memory_section = True
    shared_memory_counter = 0
    shared_memory_total = 0

    cpu_section = False
    cpuinfo = _new_cpuinfo_state()

    with open(input_file, "r", encoding="ISO-8859-1") as file:
        model_name = True
        windows_info_available = False

        memory_next = False
        perfmon_next = False

        up_counter = 0

        for line in file:
            if "[ConfigFile]" in line:
                cpf_section = True
            elif "!-- beg_mgstat --" in line:
                cpf_section = False
            elif "<div id=iostat>" in line or "<!-- end_win_perfmon -->" in line:
                break
            if cpf_section:
                line = _strip_cpf_comment(line)

            # Summary

            if "VMware" in line:
                sp_dict["platform"] = "VMware"

            if "Customer: " in line:
                customer = (line.split(":")[1]).strip()
                sp_dict["customer"] = customer

            if "overview=" in line:
                sp_dict["overview"] = (line.split("=")[1]).strip()

            # Product Version String:
            if "Version String: " in line or "Product Version String: " in line:
                sp_dict["version string"] = (line.split(":", 1)[1]).strip()

                # Extract year and dot-version from the version string, e.g.
                # "IRIS for UNIX (RHEL 8 ...) 2024.1.1 (Build ...)"
                version_text = sp_dict["version string"]
                m = re.search(r"\)\s+(\d{4})\.(\d+(?:\.\d+)*)", version_text)
                if m:
                    try:
                        sp_dict["version year"] = int(m.group(1))
                        sp_dict["version release"] = f"{m.group(1)}.{m.group(2)}"
                    except ValueError:
                        pass
                else:
                    m = re.search(r"\)\s+(\d{4})", version_text)
                    if m:
                        try:
                            sp_dict["version year"] = int(m.group(1))
                        except ValueError:
                            pass

                if "Windows" in line:
                    sp_dict["operating system"] = "Windows"
                    operating_system = "Windows"
                elif "Linux" in line:
                    sp_dict["operating system"] = "Linux"
                    operating_system = "Linux"
                elif "AIX" in line:
                    sp_dict["operating system"] = "AIX"
                    operating_system = "AIX"
                elif "Ubuntu" in line:
                    sp_dict["operating system"] = "Ubuntu"
                    operating_system = "Ubuntu"
                # Placeholder for when I care.
                elif "Oracle Solaris" in line:
                    sp_dict["operating system"] = "Unknown"
                    operating_system = "Unknown"
                else:
                    sp_dict["operating system"] = "Unknown"
                    operating_system = "Unknown"

            if "Profile run " in line:
                sp_dict["profile run"] = line.strip()

            if "Run over " in line:
                sp_dict["run over"] = line.strip()

            if "on machine" in line:
                sp_dict[f"instance"] = (line.split(" on machine ", 1)[0]).strip()
                sp_dict[f"linux hostname"] = (line.split(" on machine ", 1)[1]).strip()

            if line.startswith("up "):
                up_counter += 1
                sp_dict[f"up instance {up_counter}"] = (line.split(" ", 1)[1]).strip()

            # mgstat

            if "numberofcpus=" in line:
                sp_dict["mgstat header"] = line.strip()

                mgstat_header = sp_dict["mgstat header"].split(",")
                for item in mgstat_header:
                    if "numberofcpus" in item:
                        sp_dict["number cpus"] = item.split("=")[1].split(":")[0]

            if "NUMCPU" in line:
                sp_dict["number cpus"] = line.split("NUMCPU")[1].split(":")[1].strip()

            # Linux cpu info

            if "model name	:" in line:
                if model_name:
                    model_name = False
                    sp_dict["processor model"] = (line.split(":")[1]).strip()

            if "<div id=cpu>" in line:
                cpu_section = True
            elif "<div id=" in line:
                cpu_section = False
            if cpu_section:
                _parse_cpu_line(line, sp_dict, cpuinfo)

            # CPF file

            # CPF file

            if cpf_section:
                if line.startswith("[Databases]"):
                    databases_section = True
                elif line.startswith("[") and databases_section:
                    databases_section = False
                elif databases_section and "=" in line and not line.startswith(";"):
                    name, _, path_raw = line.strip().partition("=")
                    if name and path_raw:
                        cpf_databases.append((name, path_raw))

                if line.startswith("AlternateDirectory="):
                    sp_dict["alternate journal"] = (line.split("=")[1]).strip()
                if "CurrentDirectory=" in line and not line[0] == ";":
                    sp_dict["current journal"] = (line.split("=")[1]).strip()
                if line.startswith("globals="):
                    sp_dict["globals"] = (line.split("=")[1]).strip()
                if line.startswith("gmheap="):
                    sp_dict["gmheap"] = (line.split("=")[1]).strip()
                if line.startswith("locksiz="):
                    sp_dict["locksiz"] = (line.split("=")[1]).strip()
                if line.startswith("routines="):
                    sp_dict["routines"] = (line.split("=")[1]).strip()
                if line.startswith("wijdir="):
                    sp_dict["wijdir"] = (line.split("=")[1]).strip()
                if line.startswith("FreezeOnError="):
                    sp_dict["freeze"] = (line.split("=")[1]).strip()
                if line.startswith("Asyncwij="):
                    sp_dict["asyncwij"] = (line.split("=")[1]).strip()
                if line.startswith("wduseasyncio="):
                    sp_dict["wduseasyncio"] = (line.split("=")[1]).strip()
                if line.startswith("jrnbufs="):
                    sp_dict["jrnbufs"] = (line.split("=")[1]).strip()
                if line.startswith("AdaptiveMode="):
                    sp_dict["AdaptiveMode"] = (line.split("=")[1]).strip()
                if line.startswith("AutoParallel="):
                    sp_dict["AutoParallel"] = (line.split("=")[1]).strip()
                if line.startswith("LockThreshold="):
                    sp_dict["LockThreshold"] = (line.split("=")[1]).strip()
                if line.startswith("RTPC="):
                    sp_dict["RTPC"] = (line.split("=")[1]).strip()
                if line.startswith("FastDistinct="):
                    sp_dict["FastDistinct"] = (line.split("=")[1]).strip()
                if line.startswith("SystemMode="):
                    sp_dict["SystemMode"] = (line.split("=")[1]).strip()
                if line.startswith("DBSizesAllowed="):
                    sp_dict["DBSizesAllowed"] = (line.split("=")[1]).strip()
                if line.startswith("bbsiz="):
                    sp_dict["bbsiz"] = (line.split("=")[1]).strip()

            # Chad's metrics
            if "CACHESYS=" in line:
                sp_dict["CACHESYS"] = (line.split("=")[1]).strip()
            if "IRISSYS=" in line:
                sp_dict["IRISSYS"] = (line.split("=")[1]).strip()
            if "memlock=" in line:
                sp_dict["memlock"] = (line.split("=")[1]).strip()
            if "WebServer=" in line:
                sp_dict["WebServer"] = (line.split("=")[1]).strip()
            if "MaxServers=" in line:
                sp_dict["MaxServers"] = (line.split("=")[1]).strip()
            if "MaxServerConn=" in line:
                sp_dict["MaxServerConn"] = (line.split("=")[1]).strip()
            if "DaysBeforePurge=" in line:
                sp_dict["DaysBeforePurge"] = (line.split("=")[1]).strip()

            # %SS
            if "<div id=%SS>" in line:
                SS_info_available = True

            if SS_info_available:
                pass

            # Linux filesystem info

            if "<div id=Linuxinfo>" in line:
                linux_info_available = True

            if linux_info_available:
                if "/dev/mapper:" in line:
                    dev_mapper_section = True

                if dev_mapper_section:
                    if "->" in line:
                        sp_dict[f"dev mapper {dev_mapper_counter}"] = line.strip()
                        dev_mapper_counter += 1

                    if dev_mapper_counter > 0 and "rw" not in line:
                        dev_mapper_section = False

            if "<div id=df-m>" in line:
                filesystem_info_available = True

            if filesystem_info_available:
                if "Filesystem " in line:
                    filesystem_section = True

                if filesystem_section and "</pre>" in line:
                    filesystem_section = False

                if filesystem_section:
                    sp_dict[f"filesystem df {filesystem_counter}"] = line.strip()
                    filesystem_counter += 1

            if "Shared Memory Segments" in line:
                shared_memory_available = True

            if shared_memory_available:
                if "key" in line:
                    shared_memory_section = True

                if shared_memory_section and line.strip() == "":
                    shared_memory_section = False
                    shared_memory_available = False
                    sp_dict[
                        f"Shared memory ipcs {shared_memory_counter}"
                    ] = f"Total shared memory used: {int(shared_memory_total/1024/1024):,} MB"
                    sp_dict["Shared memory segment total"] = shared_memory_total

                if shared_memory_section:
                    if "key" not in line and "----" not in line:
                        shared_memory_columns = line.split()
                        shared_memory_bytes = int(shared_memory_columns[4])
                        shared_memory_total += shared_memory_bytes

                    sp_dict[f"Shared memory ipcs {shared_memory_counter}"] = line.strip()
                    shared_memory_counter += 1

            # Linux kernel
            if "vm.overcommit_memory" in line:
                sp_dict["overcommit_memory"] = (line.split("=")[1]).strip()

            if re.search(r"\bkernel\.numa_balancing\s*=", line):
                sp_dict["kernel.numa_balancing"] = (line.split("=")[1]).strip()

            if "vm.max_map_count" in line:
                sp_dict["vm.max_map_count"] = (line.split("=")[1]).strip()

            if "open files" in line and "(-n)" in line:
                # Format: "open files                      (-n)   1024"
                sp_dict["ulimit open files"] = line.split("(-n)")[1].strip()

            if "swappiness" in line:
                sp_dict["swappiness"] = (line.split("=")[1]).strip()

            # Number hugepages = shared memory. eg 48GB/2048 = 24576
            if "vm.nr_hugepages" in line:
                sp_dict["vm.nr_hugepages"] = (line.split("=")[1]).strip()

            # hugetlbfs on /dev/hugepages type hugetlbfs (rw,relatime,pagesize=2M)
            if "hugetlbfs pagesize" in line:
                sp_dict["hugetlbfs pagesize"] = (line.split("pagesize=")[1]).strip()

            # Shared memory must be greater than hugepages in bytes (IRIS shared memory)
            if "kernel.shmmax" in line:
                sp_dict["kernel.shmmax"] = (line.split("=")[1]).strip()
            if "kernel.shmall" in line:
                sp_dict["kernel.shmall"] = (line.split("=")[1]).strip()

            if "max locked memory" in line:
                sp_dict["max locked memory"] = (line.split(")")[1]).strip()

            # dirty_* parameters are not relevant if using async IO – which any IRIS-based install should be.
            # # dirty background ratio = 5
            # if "vm.dirty_background_ratio" in line:
            #     sp_dict["vm.dirty_background_ratio"] = (line.split("=")[1]).strip()
            #
            # # dirty ratio = 10
            # if "vm.dirty_ratio" in line:
            #     sp_dict["vm.dirty_ratio"] = (line.split("=")[1]).strip()

            # Linux free

            if memory_next:
                if "Memtotal" in line:
                    pass
                else:
                    # Note memory is reported in MB e.g.16004 is 16 GB (uses "free -m ....")
                    parts = line.split(",")
                    if len(parts) > 2:
                        sp_dict["memory MB"] = parts[2].strip()
                    memory_next = False
            if "<div id=free>" in line:
                memory_next = True

            # Windows info
            if "Windows info" in line:
                windows_info_available = True

            if windows_info_available:
                if "Host Name:" in line:
                    sp_dict["windows host name"] = (line.split(":")[1]).strip()
                if "OS Name:" in line:
                    sp_dict["windows os name"] = (line.split(":")[1]).strip()
                if "[01]: Intel64 Family" in line:
                    sp_dict["windows processor"] = (line.split(":")[1]).strip()
                if "Time Zone:" in line:
                    sp_dict["windows time zone"] = line.strip()
                if "Total Physical Memory:" in line:
                    sp_dict["windows total memory"] = (line.split(":")[1]).strip()
                if "hypervisor" in line:
                    sp_dict["windows hypervisor"] = line.strip()

            # Windows perform

            if perfmon_next:
                sp_dict["perfmon_header"] = line.strip()
                perfmon_next = False
            if "beg_win_perfmon" in line:
                perfmon_next = True

            # AIX
            if operating_system == "AIX":
                if "Processor Type:" in line:
                    sp_dict["processor model"] = (line.split(":")[1]).strip()
                if "smt_enabled true" in line:
                    sp_dict["AIX SMT enabled"] = True
                if "smt_threads" in line:
                    sp_dict["AIX SMT"] = f'{(line.split(" ")[1]).strip()}'
                if "Number Of Processors:" in line:
                    sp_dict["Number Of Processors"] = f'{(line.split(":")[1]).strip()}'
                if "Memory Size:" in line:
                    sp_dict["memory MB"] = (line.split(":")[1]).split()[0].strip()
                # System configuration: lcpu=8 ent=0.2 mode=Uncapped
                if "System configuration: lcpu" in line and "mode=" in line:
                    sp_dict["entitlement"] = (line.split(":")[1]).strip()

                # Number Of Processors: 10
                # Memory Size: 24576 MB
                # smt_threads 8

    # # Debug
    # for key in sp_dict:
    #     print(f"{key} : {sp_dict[key]}")

    # Tidy up not found keys

    if "asyncwij" not in sp_dict:
        sp_dict["asyncwij"] = 0
    if "wduseasyncio" not in sp_dict:
        sp_dict["wduseasyncio"] = 0

    if "processor model" not in sp_dict:
        if "windows processor" not in sp_dict:
            sp_dict["processor model"] = "Unknown Processor"
        else:
            sp_dict["processor model"] = sp_dict["windows processor"]

    if "memory MB" not in sp_dict:
        if "windows total memory" in sp_dict:
            # Extract numbers only. Eg there may be point, commas, letters, and others from around the world.
            sp_dict["memory MB"] = int("".join(i for i in sp_dict["windows total memory"] if i.isdigit()))
        else:
            sp_dict["memory MB"] = 0

    _finalise_cpu_topology(sp_dict, cpuinfo)

    sp_dict["cpf_databases"] = cpf_databases

    return sp_dict


def _plural(n, word):
    return word if n == 1 else f"{word}s"


def cpu_topology_log_lines(sp_dict):
    host_type = sp_dict.get("cpu host type")
    if host_type is None:
        return ""
    sockets = sp_dict["lscpu sockets"]
    cores_per_socket = sp_dict["lscpu cores per socket"]
    threads_per_core = sp_dict["lscpu threads per core"]

    line = (
        f"CPU topology     : {sockets} {_plural(sockets, 'socket')} x "
        f"{cores_per_socket} {_plural(cores_per_socket, 'core')} x "
        f"{threads_per_core} {_plural(threads_per_core, 'thread')} per core"
    )
    if host_type == "virtual":
        vendor = sp_dict.get("hypervisor vendor") or "the hypervisor"
        line += f" (as presented by {vendor}, not host physical cores)"
    out = line + "\n"

    if host_type == "bare metal":
        threads = sp_dict.get("lscpu cpus", sockets * cores_per_socket * threads_per_core)
        ht = "Hyper-Threading enabled" if threads_per_core > 1 else "no Hyper-Threading"
        out += f"Physical cores   : {sockets * cores_per_socket}\n"
        out += f"Threads          : {threads} ({ht})\n"

    if "lscpu numa nodes" in sp_dict:
        out += f"NUMA nodes       : {sp_dict['lscpu numa nodes']}\n"
    return out


def cpu_topology_yaml(sp_dict):
    host_type = sp_dict.get("cpu host type")
    if host_type is None:
        return ""
    out = f"  CPU host type: {host_type}\n"
    if sp_dict.get("hypervisor vendor"):
        out += f"  Hypervisor vendor: {sp_dict['hypervisor vendor'].replace(':', '-')}\n"
    out += f"  Sockets: {sp_dict['lscpu sockets']}\n"
    out += f"  Cores per socket: {sp_dict['lscpu cores per socket']}\n"
    out += f"  Threads per core: {sp_dict['lscpu threads per core']}\n"
    if "lscpu numa nodes" in sp_dict:
        out += f"  NUMA nodes: {sp_dict['lscpu numa nodes']}\n"
    if host_type == "bare metal":
        out += f"  Physical cores: {sp_dict['lscpu sockets'] * sp_dict['lscpu cores per socket']}\n"
    out += f"  CPU topology source: {sp_dict['cpu topology source']}\n"
    return out


def build_log(sp_dict):
    # Build log for cut and paste

    pass_count = warn_count = recommend_count = 0
    app_pass_count = app_warn_count = 0
    swappiness_max = 10
    swappiness_low_memory = 5
    swappiness_high_memory_gb = 64
    swappiness_high_memory_server = True
    swappiness_high_memory = 1

    # split up mgstat header

    mgstat_globalbuffers_mb = 0
    mgstat_routinebuffers_mb = 0

    if "mgstat header" in sp_dict:
        mgstat_header = sp_dict["mgstat header"].split(",")
        for item in mgstat_header:
            if "numberofcpus" in item:
                sp_dict["number cpus"] = item.split("=")[1].split(":")[0]
            if "globalbuffers" in item:
                # e.g. globalbuffers=3984MB:0^0^3984^0^0^0
                gb_value = item.partition("=")[2].split("MB")[0]
                try:
                    mgstat_globalbuffers_mb = int(gb_value)
                except ValueError:
                    mgstat_globalbuffers_mb = 0
            if "routinebuffers" in item:
                # e.g. routinebuffers=299MB:0^37^0^112^0^150
                rb_value = item.partition("=")[2].split("MB")[0]
                try:
                    mgstat_routinebuffers_mb = int(rb_value)
                except ValueError:
                    mgstat_routinebuffers_mb = 0

    # CPF

    if "WebServer" in sp_dict:
        if sp_dict["WebServer"] == "1":
            warn_count += 1
            sp_dict[f"warning {warn_count}"] = f"** Insecure Private Webserver Enabled! **"
            sp_dict[f"warning {warn_count} explanation"] = (
                "The IRIS Private Web Server is enabled. Many production deployments use Apache, IIS, or "
                "another front-end web server instead. Review whether the Private Web Server is required "
                "and ensure it is restricted to trusted networks if it is not intended for direct client access."
            )

    if "freeze" in sp_dict:
        if sp_dict["freeze"] == "0":
            warn_count += 1
            sp_dict[f"warning {warn_count}"] = (
                f"Journal freeze on error is not enabled. If journal IO errors occur "
                f"database activity that occurs during this period cannot be restored. "
            )
            sp_dict[f"warning {warn_count} explanation"] = (
                "When FreezeOnError=0, IRIS continues running if journal writes fail. Any database changes "
                "made during a journal IO failure cannot be recovered from the journal, risking data loss "
                "or an inconsistent state after a restore. Setting FreezeOnError=1 halts the instance "
                "immediately so no unrecoverable writes occur."
            )
        else:
            pass_count += 1
            sp_dict[f"pass {pass_count}"] = f"freeze on error is enabled."
            sp_dict[f"pass {pass_count} explanation"] = (
                "FreezeOnError=1 causes IRIS to stop processing updates if journal writes fail. This helps "
                "prevent the database from continuing to accept transactions that could not be recovered "
                "from journals."
            )

    if sp_dict["current journal"] == sp_dict["alternate journal"]:
        warn_count += 1
        sp_dict[f"warning {warn_count}"] = f"Primary Journal is the same as Alternate Journal"
        sp_dict[f"warning {warn_count} explanation"] = (
            "The primary and alternate journals should be on separate physical storage. If they share "
            "the same device and that device fails, both journal copies are lost, making point-in-time "
            "recovery impossible. Move the alternate journal to a different disk or volume."
        )

    if "globals" in sp_dict:
        # Apparently globals=0,0,,,, is legal
        parts = sp_dict["globals"].split(",")
        # Replace empty parts with '0' and convert to integers
        filled_parts = [int(part) if part else 0 for part in parts]

        # Calculate the sum of all parts
        globals_total = sum(filled_parts)

        if globals_total == 0:
            if mgstat_globalbuffers_mb > 0:
                globals_total = mgstat_globalbuffers_mb
                size_note = "The actual value in use has been read from the mgstat header instead."
            else:
                size_note = "No size is available from mgstat. The shared memory total excludes global buffers."
            warn_count += 1
            sp_dict[f"warning {warn_count}"] = "globals is set to zero in the CPF file"
            sp_dict[f"warning {warn_count} explanation"] = (
                "Global buffers are the main in-memory cache for database blocks. A zero CPF value means "
                f"IRIS is using a built-in default which may be much smaller than optimal for this system. {size_note}"
            )

        sp_dict["globals total MB"] = globals_total

        # CPF globals order is 2K,4K,8K,16K,32K,64K block sizes (MB each).
        # The block size split is unknown when the CPF uses automatic sizing.
        if sum(filled_parts) > 0:
            filled_parts += [0] * (6 - len(filled_parts))
            sp_dict["globals 8K MB"] = filled_parts[2]
            sp_dict["globals 64K MB"] = filled_parts[5]

    if "routines" in sp_dict:
        routines = sp_dict["routines"].split(",")
        routines_total = 0
        for item in routines:
            routines_total += int(item)

        if routines_total == 0:
            if mgstat_routinebuffers_mb > 0:
                routines_total = mgstat_routinebuffers_mb
                size_note = "The actual value has been read from the mgstat header instead."
            else:
                size_note = "No size is available from mgstat. The shared memory total excludes routine buffers."
            warn_count += 1
            sp_dict[f"warning {warn_count}"] = "routines is set to zero in the CPF file"
            sp_dict[f"warning {warn_count} explanation"] = (
                "Routine buffers cache compiled ObjectScript code in memory. A zero CPF value means IRIS "
                f"is using its default, which may be undersized. {size_note}"
            )

        sp_dict["routines total MB"] = routines_total

    # Chad's metrics

    if "gmheap" in sp_dict:
        # If gmheap is 0, IRIS calculates a default: 3% of global buffers, min 300MB, max ~2GB
        if int(sp_dict["gmheap"]) == 0 and "globals total MB" in sp_dict:
            globals_total_mb = sp_dict["globals total MB"]
            # Calculate 3% of global buffers in KB
            estimated_gmheap_kb = int(globals_total_mb * 1024 * 0.03)
            # Apply bounds: min 307,200 KB (300 MB), max 2,097,000 KB (~2 GB)
            gmheap_min_kb = 307200
            gmheap_max_kb = 2097000
            estimated_gmheap_kb = max(gmheap_min_kb, min(gmheap_max_kb, estimated_gmheap_kb))
            sp_dict["gmheap"] = str(estimated_gmheap_kb)
            warn_count += 1
            sp_dict[f"warning {warn_count}"] = (
                f"gmheap is set to zero in the CPF file, estimated as {estimated_gmheap_kb} KB "
                f"({round(estimated_gmheap_kb / 1024)} MB). Check messages.log for the actual value."
            )
            sp_dict[f"warning {warn_count} explanation"] = (
                "gmheap (general memory heap) is used for lock tables, process private globals, and other "
                "shared structures. When set to zero, IRIS calculates a default at startup. The estimate "
                "shown is based on the documented formula (3% of global buffers, 300 MB–2 GB). Verify the "
                "actual value in messages.log to confirm it is appropriate for your workload."
            )

        if int(sp_dict["gmheap"]) == 37568:
            warn_count += 1
            sp_dict[f"warning {warn_count}"] = f"gmheap is default"
            sp_dict[f"warning {warn_count} explanation"] = (
                "gmheap of 37568 KB (approximately 37 MB) is the old Caché/IRIS factory default and is "
                "too small for most production workloads. A larger gmheap is needed to support parallel "
                "dejournaling, large lock tables, and process private global usage."
            )

        if int(sp_dict["gmheap"]) / 1024 < 200:
            warn_count += 1
            sp_dict[f"warning {warn_count}"] = f"gmheap {sp_dict['gmheap']} size does not support parallel dejournaling"
            sp_dict[f"warning {warn_count} explanation"] = (
                "Parallel dejournaling (used during restore and mirroring catch-up) requires at least "
                "200 MB of gmheap to run multiple dejournal processes simultaneously. Below this threshold "
                "IRIS falls back to single-threaded dejournaling, which is significantly slower for large "
                "journals."
            )

    if "locksiz" in sp_dict:
        locksiz = int(sp_dict["locksiz"])
        gmheap_kb = int(sp_dict["gmheap"]) if "gmheap" in sp_dict else 0
        gmheap_bytes = gmheap_kb * 1024
        operating_system = sp_dict.get("operating system", "")

        if locksiz == 0:
            warn_count += 1
            sp_dict[
                f"warning {warn_count}"
            ] = f"locksiz is 0; lock table size is limited only by gmheap ({gmheap_kb} KB)"
            sp_dict[f"warning {warn_count} explanation"] = (
                "When locksiz=0, the IRIS lock table can grow dynamically and is limited by available "
                "gmheap rather than by a separate fixed lock table size. This is flexible, but a lock "
                "storm or very large transaction can consume gmheap that may also be needed by other "
                "shared-memory structures. Review gmheap sizing and lock behaviour for the workload."
            )
        elif locksiz == 16777216:
            # Old default for most platforms (16 MB)
            warn_count += 1
            sp_dict[f"warning {warn_count}"] = f"locksiz is at older Caché/IRIS default (16777216 bytes = 16 MB)"
            sp_dict[f"warning {warn_count} explanation"] = (
                "16 MB was the factory default in older Caché/IRIS versions. Modern applications with "
                "high concurrency or many simultaneous locks can exhaust this quickly, causing LOCK "
                "errors. Review the lock table usage in the management portal and increase if needed."
            )
        elif locksiz == 33554432 and operating_system == "AIX":
            # Old default for AIX (32 MB)
            warn_count += 1
            sp_dict[f"warning {warn_count}"] = f"locksiz is at older AIX default (33554432 bytes = 32 MB)"
            sp_dict[f"warning {warn_count} explanation"] = (
                "32 MB was the AIX-specific factory default. As with other platforms, high-concurrency "
                "workloads may exhaust this. Review actual lock table usage and resize accordingly."
            )

        # Check if locksiz is more than 50% of gmheap
        if locksiz > 0 and gmheap_bytes > 0 and locksiz > (gmheap_bytes * 0.5):
            warn_count += 1
            sp_dict[
                f"warning {warn_count}"
            ] = f"locksiz ({locksiz:,} bytes) is more than 50% of gmheap ({gmheap_bytes:,} bytes)"
            sp_dict[f"warning {warn_count} explanation"] = (
                "locksiz is carved out of gmheap. If the lock table reservation exceeds half of gmheap, "
                "the remaining gmheap available for other uses (process private globals, shared "
                "structures) may be insufficient for a busy system."
            )

    if "wijdir" in sp_dict:
        if sp_dict["wijdir"] == "":
            warn_count += 1
            sp_dict[f"warning {warn_count}"] = f"WIJ in Installation Directory"
            sp_dict[f"warning {warn_count} explanation"] = (
                "The Write Image Journal (WIJ) records before-images of database blocks during a "
                "write daemon pass. Placing it in the installation directory means it shares IO with "
                "IRIS binaries and potentially the primary journal. The WIJ is write-intensive and "
                "should be on a dedicated fast disk (ideally SSD or NVMe) separate from the database "
                "and journals to avoid IO contention."
            )

    # SQL / CPF settings

    # AdaptiveMode: SQL Adaptive Mode ON/OFF
    if "AdaptiveMode" in sp_dict:
        try:
            adaptive_mode = int(sp_dict["AdaptiveMode"])
        except ValueError:
            adaptive_mode = None

        if adaptive_mode in (0, 1):
            sp_dict["SQL Adaptive Mode"] = "ON" if adaptive_mode == 1 else "OFF"

            # Warning only if version year < 2024 and AdaptiveMode=1
            if (
                adaptive_mode == 1
                and "version year" in sp_dict
                and isinstance(sp_dict["version year"], int)
                and sp_dict["version year"] < 2024
            ):
                app_warn_count += 1
                sp_dict[f"app warning {app_warn_count}"] = (
                    f"SQL Adaptive Mode is ON (AdaptiveMode=1) but IRIS version year is " f"{sp_dict['version year']}."
                )
                sp_dict[f"app warning {app_warn_count} explanation"] = (
                    "SQL Adaptive Mode allows IRIS to adjust query execution plans using runtime "
                    "statistics. On recent IRIS versions this is generally recommended for many "
                    "workloads, but application-specific guidance and existing query-plan management "
                    "practices should be considered before changing it."
                )
            else:
                # No warning for this setting -> record as pass
                app_pass_count += 1
                sp_dict[f"app pass {app_pass_count}"] = (
                    f"SQL Adaptive Mode is {sp_dict['SQL Adaptive Mode']} " f"(AdaptiveMode={adaptive_mode})."
                )
                sp_dict[f"app pass {app_pass_count} explanation"] = (
                    "SQL Adaptive Mode allows IRIS to adjust query execution plans using runtime "
                    "statistics. On recent IRIS versions this is generally recommended for many "
                    "workloads, but application-specific guidance and existing query-plan management "
                    "practices should be considered before changing it."
                )

    # AutoParallel: Execute queries in a single process ON/OFF
    if "AutoParallel" in sp_dict:
        try:
            autoparallel = int(sp_dict["AutoParallel"])
        except ValueError:
            autoparallel = None

        if autoparallel in (0, 1):
            # AutoParallel=0 => Execute queries in a single process ON
            status = "ON" if autoparallel == 0 else "OFF"
            sp_dict["Execute queries in a single process"] = status

            if autoparallel == 1:
                # OFF is a warning
                app_warn_count += 1
                sp_dict[
                    f"app warning {app_warn_count}"
                ] = "Execute queries in a single process is OFF (AutoParallel=1)."
                sp_dict[f"app warning {app_warn_count} explanation"] = (
                    "AutoParallel=0 means SQL queries execute in a single process unless explicitly "
                    "parallelised by other mechanisms. This often provides more predictable CPU usage "
                    "for OLTP-style workloads and avoids parallel query overhead. Review before "
                    "changing on reporting or analytic workloads."
                )
            else:
                # No warning -> pass
                app_pass_count += 1
                sp_dict[f"app pass {app_pass_count}"] = "Execute queries in a single process is ON (AutoParallel=0)."
                sp_dict[f"app pass {app_pass_count} explanation"] = (
                    "AutoParallel=0 means SQL queries execute in a single process unless explicitly "
                    "parallelised by other mechanisms. This often provides more predictable CPU usage "
                    "for OLTP-style workloads and avoids parallel query overhead. Review before "
                    "changing on reporting or analytic workloads."
                )

    # LockThreshold: OK / High / Warning
    if "LockThreshold" in sp_dict:
        try:
            lock_threshold = int(sp_dict["LockThreshold"])
        except ValueError:
            lock_threshold = None

        if lock_threshold is not None:
            if lock_threshold == 10000:
                sp_dict["LockThreshold status"] = "OK"
                app_pass_count += 1
                sp_dict[f"app pass {app_pass_count}"] = "LockThreshold is 10000 (OK)."
                sp_dict[f"app pass {app_pass_count} explanation"] = (
                    "LockThreshold controls when IRIS may escalate large numbers of row-level locks "
                    "into broader locks. Higher values delay escalation and may increase lock table "
                    "memory consumption during large transactions."
                )
            elif lock_threshold == 100000:
                sp_dict["LockThreshold status"] = "High"
                app_warn_count += 1
                sp_dict[
                    f"app warning {app_warn_count}"
                ] = "LockThreshold is 100000 (High). Review lock table threshold, see app documentation."
                sp_dict[f"app warning {app_warn_count} explanation"] = (
                    "LockThreshold controls when IRIS may escalate large numbers of row-level locks "
                    "into broader locks. Higher values delay escalation and may increase lock table "
                    "memory consumption during large transactions."
                )
            else:
                sp_dict["LockThreshold status"] = "Warning"
                app_warn_count += 1
                sp_dict[f"app warning {app_warn_count}"] = f"LockThreshold is {lock_threshold}, see app documentation."
                sp_dict[f"app warning {app_warn_count} explanation"] = (
                    "LockThreshold controls when IRIS may escalate large numbers of row-level locks "
                    "into broader locks. Higher values delay escalation and may increase lock table "
                    "memory consumption during large transactions."
                )

    # FastDistinct: OFF is correct for some applications
    if "FastDistinct" in sp_dict:
        try:
            fast_distinct = int(sp_dict["FastDistinct"])
        except ValueError:
            fast_distinct = None

        if fast_distinct in (0, 1):
            if fast_distinct == 1:
                app_warn_count += 1
                sp_dict[f"app warning {app_warn_count}"] = "FastDistinct is ON (FastDistinct=1). Review against application and query workload requirements."
                sp_dict[f"app warning {app_warn_count} explanation"] = (
                    "FastDistinct enables an optimisation for some SQL DISTINCT queries. Disabling it "
                    "ensures results are derived from stored data values rather than relying on certain "
                    "index-based optimisations. Confirm the correct setting for the application and "
                    "query workload."
                )
            else:
                app_pass_count += 1
                sp_dict[f"app pass {app_pass_count}"] = "FastDistinct is OFF (FastDistinct=0)."
                sp_dict[f"app pass {app_pass_count} explanation"] = (
                    "FastDistinct enables an optimisation for some SQL DISTINCT queries. Disabling it "
                    "ensures results are derived from stored data values rather than relying on certain "
                    "index-based optimisations. Confirm the correct setting for the application and "
                    "query workload."
                )

    # DBSizesAllowed: 8192,65536 is required for some applications (example check)
    if "DBSizesAllowed" in sp_dict:
        dbs = sp_dict["DBSizesAllowed"].strip()
        if "65536" in dbs:
            app_pass_count += 1
            sp_dict[f"app pass {app_pass_count}"] = f"DBSizesAllowed includes 64KB block size ({dbs})."
            sp_dict[f"app pass {app_pass_count} explanation"] = (
                "DBSizesAllowed controls which database block sizes IRIS is permitted to mount. If a "
                "database uses a block size that is not listed, IRIS will refuse to mount that database. "
                "Include only the block sizes required by the databases used in this environment."
            )
        else:
            app_warn_count += 1
            sp_dict[f"app warning {app_warn_count}"] = f"DBSizesAllowed does not include 64KB block size ({dbs}). Verify block sizes required for this environment."
            sp_dict[f"app warning {app_warn_count} explanation"] = (
                "DBSizesAllowed controls which database block sizes IRIS is permitted to mount. If a "
                "database uses a block size that is not listed, IRIS will refuse to mount that database. "
                "Include only the block sizes required by the databases used in this environment."
            )

    # RTPC: ON/OFF, always report as a pass (no warning defined)
    if "RTPC" in sp_dict:
        try:
            rtpc_val = int(sp_dict["RTPC"])
        except ValueError:
            rtpc_val = None

        if rtpc_val in (0, 1):
            rtpc_status = "ON" if rtpc_val == 1 else "OFF"
            sp_dict["RTPC status"] = rtpc_status
            app_pass_count += 1
            sp_dict[f"app pass {app_pass_count}"] = f"RTPC is {rtpc_status} (RTPC={rtpc_val})."
            sp_dict[f"app pass {app_pass_count} explanation"] = (
                "RTPC (Runtime Plan Choice) allows IRIS to evaluate alternative SQL execution strategies "
                "using runtime statistics. This can improve query performance when actual data "
                f"distributions differ from optimizer estimates. It is currently {rtpc_status}."
            )

    # bbsiz: -1 is recommended from IRIS 2022.2+
    if "bbsiz" in sp_dict:
        try:
            bbsiz_val = int(sp_dict["bbsiz"])
        except ValueError:
            bbsiz_val = None

        if bbsiz_val is not None:
            version_year = sp_dict.get("version year", 0)
            if bbsiz_val == -1:
                pass_count += 1
                sp_dict[f"pass {pass_count}"] = f"bbsiz is -1 (unlimited per-process memory, recommended for IRIS 2022.2+)."
                sp_dict[f"pass {pass_count} explanation"] = (
                    "bbsiz=-1 removes the per-process memory limit, which is the recommended setting "
                    "from IRIS 2022.2 onwards. Earlier versions used a fixed default (typically 524288 KB) "
                    "that can be too small for processes that handle large globals or complex queries."
                )
            elif isinstance(version_year, int) and version_year >= 2022 and bbsiz_val != -1:
                warn_count += 1
                sp_dict[f"warning {warn_count}"] = (
                    f"bbsiz is {bbsiz_val:,} KB. From IRIS 2022.2 onwards, set bbsiz=-1 to remove "
                    f"the per-process memory limit."
                )
                sp_dict[f"warning {warn_count} explanation"] = (
                    "bbsiz controls the maximum amount of private memory an IRIS process can allocate. "
                    "Modern workloads may exceed historic per-process limits. In IRIS 2022.2 and later, "
                    "many environments use bbsiz=-1 to remove this limit, but the setting should be "
                    "validated against operational and support requirements."
                )

    # wduseasyncio / asyncwij: informational
    if "wduseasyncio" in sp_dict or "asyncwij" in sp_dict:
        wduseasyncio = int(sp_dict.get("wduseasyncio", 0))
        asyncwij = int(sp_dict.get("asyncwij", 0))
        if wduseasyncio == 1:
            pass_count += 1
            sp_dict[f"pass {pass_count}"] = f"AsyncIO is enabled (wduseasyncio=1, Asyncwij={asyncwij}). Recommended for all-flash/NVMe storage."
            sp_dict[f"pass {pass_count} explanation"] = (
                "AsyncIO allows IRIS to issue multiple I/O requests concurrently, improving throughput "
                "and reducing latency on modern storage systems. When combined with direct I/O, "
                "filesystem cache usage is reduced because IRIS already maintains its own database "
                "cache. Review storage vendor and IRIS guidance before changing this setting."
            )
        else:
            pass_count += 1
            sp_dict[f"pass {pass_count}"] = f"AsyncIO is not enabled (wduseasyncio={wduseasyncio}). Consider enabling for all-flash/NVMe storage."
            sp_dict[f"pass {pass_count} explanation"] = (
                "AsyncIO allows IRIS to issue multiple I/O requests concurrently, improving throughput "
                "and reducing latency on modern storage systems. When combined with direct I/O, "
                "filesystem cache usage is reduced because IRIS already maintains its own database "
                "cache. Review storage vendor and IRIS guidance before changing this setting."
            )

    # Linux kernel
    if "overcommit_memory" in sp_dict:
        if not sp_dict["overcommit_memory"] == "0":
            warn_count += 1
            sp_dict[f"warning {warn_count}"] = (
                f"overcommit memory is {sp_dict['overcommit_memory']}. "
                f"For database servers, the recommended setting is heuristic overcommit handling (0). "
            )
            sp_dict[f"warning {warn_count} explanation"] = (
                "vm.overcommit_memory controls whether the kernel allows processes to allocate more "
                "virtual memory than is physically available. Value 1 (always overcommit) can allow "
                "memory allocations that later trigger the OOM killer, which can abruptly kill IRIS "
                "processes. Value 0 (heuristic) uses a reasonable estimate and is recommended for "
                "database servers."
            )
        else:
            pass_count += 1
            sp_dict[f"pass {pass_count}"] = f"overcommit memory is {sp_dict['overcommit_memory']} (heuristic)"
            sp_dict[f"pass {pass_count} explanation"] = (
                "vm.overcommit_memory=0 uses heuristic overcommit handling. The kernel estimates "
                "whether memory allocations are safe before allowing them. This is the default and "
                "commonly recommended setting for IRIS database servers."
            )

    if "kernel.numa_balancing" in sp_dict:
        try:
            numa_balancing = int(sp_dict["kernel.numa_balancing"])
        except ValueError:
            numa_balancing = None

        if numa_balancing == 1:
            warn_count += 1
            sp_dict[f"warning {warn_count}"] = (
                f"kernel.numa_balancing is enabled (1). On NUMA systems with HugePages, automatic NUMA "
                f"balancing can cause page migration latency. Recommended: kernel.numa_balancing=0."
            )
            sp_dict[f"warning {warn_count} explanation"] = (
                "Automatic NUMA balancing periodically attempts to move memory closer to the CPUs "
                "using it. On systems using static HugePages, this can add overhead with little "
                "benefit because HugePages cannot be migrated in the same way as normal pages. "
                "Review whether kernel.numa_balancing=0 is appropriate for production database hosts."
            )
        elif numa_balancing == 0:
            pass_count += 1
            sp_dict[f"pass {pass_count}"] = "kernel.numa_balancing is disabled (0). Recommended for NUMA systems using static HugePages."
            sp_dict[f"pass {pass_count} explanation"] = (
                "Automatic NUMA balancing periodically attempts to move memory closer to the CPUs "
                "using it. On systems using static HugePages, this can add overhead with little "
                "benefit because HugePages cannot be migrated in the same way as normal pages. "
                "Review whether kernel.numa_balancing=0 is appropriate for production database hosts."
            )

    if "vm.max_map_count" in sp_dict:
        try:
            max_map_count = int(sp_dict["vm.max_map_count"])
        except ValueError:
            max_map_count = None

        recommended_max_map_count = 131060
        if max_map_count is not None:
            if max_map_count < recommended_max_map_count:
                warn_count += 1
                sp_dict[f"warning {warn_count}"] = (
                    f"vm.max_map_count is {max_map_count:,}. Recommended minimum is {recommended_max_map_count:,} for IRIS."
                )
                sp_dict[f"warning {warn_count} explanation"] = (
                    "vm.max_map_count limits the number of virtual memory areas a process can create. "
                    "IRIS can use many mappings for databases, shared memory, libraries, and other "
                    "resources. If the limit is too low, processes may fail with memory-mapping or "
                    "ENOMEM errors. Set this to at least the recommended IRIS value."
                )
            else:
                pass_count += 1
                sp_dict[f"pass {pass_count}"] = f"vm.max_map_count is {max_map_count:,} (recommended minimum is {recommended_max_map_count:,})."
                sp_dict[f"pass {pass_count} explanation"] = (
                    "vm.max_map_count limits the number of virtual memory areas a process can create. "
                    "IRIS can use many mappings for databases, shared memory, libraries, and other "
                    "resources. If the limit is too low, processes may fail with memory-mapping or "
                    "ENOMEM errors. Set this to at least the recommended IRIS value."
                )

    if "ulimit open files" in sp_dict:
        try:
            open_files = int(sp_dict["ulimit open files"])
        except ValueError:
            open_files = None

        recommended_open_files = 8192
        if open_files is not None:
            if open_files < recommended_open_files:
                warn_count += 1
                sp_dict[f"warning {warn_count}"] = (
                    f"ulimit open files (nofile) is {open_files:,}. Recommended minimum for IRIS is "
                    f"{recommended_open_files:,} (ideally 65535)."
                )
                sp_dict[f"warning {warn_count} explanation"] = (
                    "nofile limits the number of file descriptors available to the IRIS service "
                    "account. Databases, journal files, network sockets, devices, pipes, and other "
                    "resources consume file descriptors. A low value can cause 'too many open files' "
                    "errors, connection failures, or operational instability. Set this to at least "
                    "the recommended IRIS minimum, and preferably higher for larger systems."
                )
            else:
                pass_count += 1
                sp_dict[f"pass {pass_count}"] = f"ulimit open files (nofile) is {open_files:,}."
                sp_dict[f"pass {pass_count} explanation"] = (
                    "nofile limits the number of file descriptors available to the IRIS service "
                    "account. Databases, journal files, network sockets, devices, pipes, and other "
                    "resources consume file descriptors. A low value can cause 'too many open files' "
                    "errors, connection failures, or operational instability. Set this to at least "
                    "the recommended IRIS minimum, and preferably higher for larger systems."
                )

    if "swappiness" in sp_dict:
        # Is memory more or less than 64GB
        if "memory MB" in sp_dict:
            if round(int(sp_dict["memory MB"]) / 1024) < swappiness_high_memory_gb:
                swappiness_high_memory_server = False

        # What is the recommendation for servers over 64GB
        if swappiness_high_memory_server:
            # If swappiness greater than 5, recommend 1.
            if int(sp_dict["swappiness"]) > swappiness_low_memory:
                warn_count += 1
                sp_dict[f"warning {warn_count}"] = (
                    f"swappiness is {sp_dict['swappiness']}. "
                    f"For database systems with greater than {str(swappiness_high_memory_gb)} GB memory "
                    f"{str(swappiness_high_memory)} "
                    f"is recommended to adjust how aggressive the Linux kernel swaps memory "
                    f"pages to disk. "
                )
                sp_dict[f"warning {warn_count} explanation"] = (
                    f"vm.swappiness={sp_dict['swappiness']} makes the kernel strongly prefer RAM over "
                    "swap. This is commonly used on large-memory database servers. It does not directly "
                    "affect HugePage-backed shared memory, but it helps reduce unnecessary swapping of "
                    "other process and operating-system memory."
                )
            else:
                pass_count += 1
                sp_dict[f"pass {pass_count}"] = f"swappiness is {sp_dict['swappiness']}"
                sp_dict[f"pass {pass_count} explanation"] = (
                    f"vm.swappiness={sp_dict['swappiness']} makes the kernel strongly prefer RAM over "
                    "swap. This is commonly used on large-memory database servers. It does not directly "
                    "affect HugePage-backed shared memory, but it helps reduce unnecessary swapping of "
                    "other process and operating-system memory."
                )
        else:
            # If swappiness greater than 10, recommend 5.
            if int(sp_dict["swappiness"]) > swappiness_max:
                warn_count += 1
                sp_dict[f"warning {warn_count}"] = (
                    f"swappiness is {sp_dict['swappiness']}. "
                    f"For database systems with less than {str(swappiness_high_memory_gb)} GB memory "
                    f"{str(swappiness_low_memory)} "
                    f"is recommended to adjust how aggressive the Linux kernel swaps memory "
                    f"pages to disk. "
                )
                sp_dict[f"warning {warn_count} explanation"] = (
                    f"vm.swappiness={sp_dict['swappiness']} makes the kernel strongly prefer RAM over "
                    "swap. This is commonly used on large-memory database servers. It does not directly "
                    "affect HugePage-backed shared memory, but it helps reduce unnecessary swapping of "
                    "other process and operating-system memory."
                )
            else:
                pass_count += 1
                sp_dict[f"pass {pass_count}"] = f"swappiness is {sp_dict['swappiness']}"
                sp_dict[f"pass {pass_count} explanation"] = (
                    f"vm.swappiness={sp_dict['swappiness']} makes the kernel strongly prefer RAM over "
                    "swap. This is commonly used on large-memory database servers. It does not directly "
                    "affect HugePage-backed shared memory, but it helps reduce unnecessary swapping of "
                    "other process and operating-system memory."
                )

    # memory comes from Linux free or from Windows info

    # CPF memlock bit flags. Not the same thing as the ulimit "max locked memory" check below.
    if sp_dict.get("memlock", "").isdecimal():
        memlock = int(sp_dict["memlock"])
        memlock_text = describe_memlock(memlock)
        if memlock & MEMLOCK_LARGE_PAGES_DISABLED:
            warn_count += 1
            sp_dict[f"warning {warn_count}"] = f"{memlock_text} disables Huge/Large pages"
            sp_dict[f"warning {warn_count} explanation"] = (
                "The LargePagesDisabled flag (32) in the CPF memlock parameter stops IRIS using Huge/Large "
                "pages for shared memory, even if the operating system has them configured. It also causes "
                "LargePagesRequired (64) to be ignored. Remove this flag unless there is a specific reason "
                "for it. An IRIS restart is required for the change to take effect."
            )
        elif memlock & MEMLOCK_LARGE_PAGES_REQUIRED:
            pass_count += 1
            sp_dict[f"pass {pass_count}"] = f"{memlock_text} enforces Huge/Large pages"
            sp_dict[f"pass {pass_count} explanation"] = (
                "The LargePagesRequired flag (64) in the CPF memlock parameter makes IRIS startup abort "
                "rather than silently fall back to small pages. Without BackoffDisabled (128), IRIS may "
                "still start with less shared memory than configured; memlock=192 sets both flags."
            )
        else:
            warn_count += 1
            sp_dict[f"warning {warn_count}"] = f"{memlock_text} does not enforce Huge/Large pages"
            sp_dict[f"warning {warn_count} explanation"] = (
                "The CPF memlock parameter is a set of flags controlling how IRIS allocates shared memory at "
                "startup. Without LargePagesRequired (64), IRIS falls back to small pages if it cannot "
                "allocate enough Huge/Large pages, which can go unnoticed and reduce performance. Consider "
                "memlock=64, or memlock=192 to also stop startup if the full configured memory cannot be "
                "allocated (BackoffDisabled, 128). With these flags IRIS will not start if the pages are "
                "unavailable, so confirm Huge/Large pages are configured and sized correctly first. An IRIS "
                "restart is required for the change to take effect."
            )

        # Huge pages are configured, so recommend making IRIS insist on them
        fully_enforced = (
            memlock & MEMLOCK_LARGE_PAGES_REQUIRED
            and memlock & MEMLOCK_BACKOFF_DISABLED
            and not memlock & MEMLOCK_LARGE_PAGES_DISABLED
        )
        nr_hugepages = str(sp_dict.get("vm.nr_hugepages", ""))
        if not fully_enforced and nr_hugepages.isdecimal() and int(nr_hugepages) > 0:
            recommend_count += 1
            sp_dict[f"recommend {recommend_count}"] = (
                f"HugePages are configured: memlock=192 is recommended in the CPF file (currently {memlock}), so "
                f"IRIS starts only if all of its shared memory is allocated in HugePages."
            )
            sp_dict[f"recommend {recommend_count} explanation"] = (
                "memlock=192 combines two flags. LargePagesRequired (64) stops IRIS silently falling back to "
                "small pages, which would leave the reserved HugePages unused, add page-table overhead and "
                "allow shared memory to be paged out. BackoffDisabled (128) stops IRIS silently starting with "
                "less memory, such as smaller global buffers, than configured. The result is a clear startup "
                "failure instead of a hidden performance problem. The trade-off is that IRIS will not start if "
                "there are not enough free HugePages, so first confirm in messages.log that shared memory is "
                "allocated in HugePages and leave some headroom. In Kubernetes, every node that can run the "
                "pod needs enough free HugePages. An IRIS restart is required for the change to take effect."
            )

    if "memory MB" in sp_dict:
        # # Sets the default size of huge pages to x megabytes.
        # if "hugetlbfs pagesize" in sp_dict:
        #     pagesize, pagesize_text = separate_int_and_text(sp_dict["hugetlbfs pagesize"])

        huge_page_size_kb = 2048

        sp_dict["memory GB"] = f"{round(int(sp_dict['memory MB']) / 1024)}"

        # Basic shared memory calculation
        sp_dict["shared memory MB"] = (
            sp_dict["globals total MB"] + sp_dict["routines total MB"] + round(int(sp_dict["gmheap"]) / 1024)
        )
        sp_dict[
            "shared memory calc"
        ] = f"globals {sp_dict['globals total MB']} MB + routines {sp_dict['routines total MB']} MB + gmheap {round(int(sp_dict['gmheap']) / 1024)} MB"

        # Estimate total shared memory (e.g. for huge pages) based on 2022.1 calculations
        all_present = False
        if "routines total MB" in sp_dict:
            routine_buffers_mb = int(sp_dict["routines total MB"])
            if "gmheap" in sp_dict:
                gmheap_in_mb = int(int(sp_dict["gmheap"]) / 1024)
                if "number cpus" in sp_dict:
                    number_of_logical_cpus = int(sp_dict["number cpus"])
                if "jrnbufs" in sp_dict:
                    jrnbufs_in_mb = int(sp_dict["jrnbufs"])
                    if "MaxServerConn" in sp_dict:
                        MaxServerConn = int(sp_dict["MaxServerConn"])
                        if "MaxServers" in sp_dict:
                            MaxServers = int(sp_dict["MaxServers"])
                            if "globals total MB" in sp_dict:
                                global_buffers_mb = int(sp_dict["globals total MB"])
                                all_present = True

        if all_present:
            total_shared_memory = shared_memory_estimate(
                global_buffers_mb,
                routine_buffers_mb,
                gmheap_in_mb,
                number_of_logical_cpus,
                jrnbufs_in_mb,
                MaxServerConn,
                MaxServers,
            )

            sp_dict["Estimated total IRIS shared memory"] = total_shared_memory
            sp_dict["Estimated total IRIS shared memory text"] = (
                f"Estimated total shared memory (MB):\n"
                f"[global buffers in MB] * 1.08 + [routine buffers in MB] * 1.02 + [gmheap in MB] + \n"
                f"  2 * [number of logical CPUs] + [jrnbufs in MB] + 2 * ( [MaxServerConn] + [MaxServers]) + "
                f"300 [overall fixed padding]\n\n"
                f"[{global_buffers_mb}] * 1.08 + [{routine_buffers_mb}] * 1.02 + [{gmheap_in_mb}] + \n"
                f"  2 * [{number_of_logical_cpus}] + [{jrnbufs_in_mb}] + 2 * ( [{MaxServerConn}] + [{MaxServers}]) + "
                f"300 [overall fixed padding]\n\n"
                f"See https://docs.intersystems.com/irislatest/csp/docbook/DocBook.UI.Page.cls"
                f"?KEY=ARES#ARES_memory_plan_estimate\n"
            )

        sp_dict["75pct memory MB"] = round(int(sp_dict["memory MB"]) * 0.75)
        sp_dict["75pct memory number huge pages"] = round((sp_dict["75pct memory MB"] * 1024) / huge_page_size_kb)

        if "vm.nr_hugepages" in sp_dict:
            if int(sp_dict["vm.nr_hugepages"]) == 0:
                warn_count += 1
                sp_dict[f"warning {warn_count}"] = (
                    f"HugePages are not set. Consider huge page memory space for production instances to improve "
                    f"performance and efficiency and to protect the shared memory from paging out. "
                    f"Specifying HugePages much higher than the shared memory amount is not advisable because the "
                    f"unused memory is not available to other components."
                )
                sp_dict[f"warning {warn_count} explanation"] = (
                    "Linux HugePages (2 MB pages vs the default 4 KB) offer two important benefits for "
                    "IRIS: (1) Shared memory allocated on HugePages cannot be swapped out, protecting "
                    "global buffers from being paged to disk under memory pressure. (2) Fewer TLB "
                    "entries are needed to map the same amount of memory, reducing TLB miss overhead "
                    "on large-memory servers. Without HugePages, a memory-pressured OS can page out "
                    "IRIS global buffers, causing sudden latency spikes as data must be re-read from "
                    "storage. Set vm.nr_hugepages to cover the full IRIS shared memory footprint."
                )

                recommend_count += 1
                sp_dict[f"recommend {recommend_count}"] = (
                    f"Set HugePages, see IRIS documentation: "
                    f"https://docs.intersystems.com/irislatest/csp/docbook/Doc.View"
                    f".cls?KEY=GCI_prepare_install#GCI_memory_big_linux "
                )

                recommend_count += 1
                total_memory_mb = int(sp_dict["memory MB"])  # 0 if not found in the file
                if total_memory_mb > 0:
                    msg = f"Total memory is {total_memory_mb:,} MB, 75% of total memory is {int(sp_dict['75pct memory MB']):,} MB."
                else:
                    msg = "Total memory was not found in the file, so shared memory cannot be compared with it."
                sp_dict[f"recommend {recommend_count}"] = msg

                recommend_count += 1
                msg = f"Shared memory (globals+routines+gmheap+other) is {sp_dict['shared memory MB']:,} MB."
                if total_memory_mb > 0:
                    msg += f" ({round((sp_dict['shared memory MB'] / total_memory_mb) * 100):,}% of total memory)."
                sp_dict[f"recommend {recommend_count}"] = msg

                recommend_count += 1
                # If all the info for full estimate use that, else ballpark
                if "Estimated total IRIS shared memory" in sp_dict:
                    msg = (
                        f"Number of HugePages for {huge_page_size_kb} KB page size for {sp_dict['Estimated total IRIS shared memory']:,} MB "
                        f"is {round((sp_dict['Estimated total IRIS shared memory'] * 1024) / huge_page_size_kb)}"
                    )
                else:
                    shared_memory_plus_8pct = round(sp_dict["shared memory MB"] * 1.08)
                    msg = (
                        f"Number of HugePages for {huge_page_size_kb} KB page size for ({sp_dict['shared memory MB']:,} MB + 8% buffer = {shared_memory_plus_8pct:,} MB) "
                        f"is {round((shared_memory_plus_8pct * 1024) / huge_page_size_kb)}"
                    )

                sp_dict[f"recommend {recommend_count}"] = msg

                if "max locked memory" in sp_dict:
                    if sp_dict["max locked memory"].isdigit():
                        if int(sp_dict["max locked memory"]) < 100:
                            warn_count += 1
                            sp_dict[f"warning {warn_count}"] = (
                                f"max locked memory {sp_dict['max locked memory']} kb too "
                                f"small to lock shared memory segment in memory without huge "
                                f"pages (see ulimit -a) "
                            )
                            sp_dict[f"warning {warn_count} explanation"] = (
                                "memlock controls how much memory a process may lock into RAM. HugePages "
                                "themselves are not swappable, but memlock can still matter when IRIS is "
                                "configured to explicitly lock memory or enforce startup behaviour. Review "
                                "IRIS and operating-system guidance to determine whether memlock should be "
                                "unlimited or set large enough for the IRIS shared memory footprint."
                            )

            # Huge pages is specified, validate
            else:
                sp_dict["hugepages MB"] = round(int(sp_dict["vm.nr_hugepages"]) * huge_page_size_kb / 1024)
                recommend_count += 1
                sp_dict[f"recommend {recommend_count}"] = (
                    "Verify Transparent Huge Pages (THP) are disabled: check /sys/kernel/mm/transparent_hugepage/enabled "
                    "shows 'never'. Add transparent_hugepage=never to GRUB_CMDLINE_LINUX in /etc/default/grub and "
                    "rebuild with grub2-mkconfig. THP can interfere with HugePages and cause unpredictable latency."
                )
                sp_dict[f"recommend {recommend_count} explanation"] = (
                    "Transparent Huge Pages dynamically promotes normal memory pages into larger pages. "
                    "Database systems that use explicitly configured HugePages usually perform more "
                    "predictably with THP disabled, because THP can introduce memory compaction stalls "
                    "and latency spikes. Confirm THP is disabled for production IRIS database servers "
                    "unless there is a specific reason to keep it enabled."
                )

                if sp_dict["hugepages MB"] < sp_dict["shared memory MB"]:
                    warn_count += 1
                    sp_dict[
                        f"warning {warn_count}"
                    ] = f"shared memory is {sp_dict['shared memory MB']:,} MB hugepages is {sp_dict['hugepages MB']:,} MB"
                    sp_dict[f"warning {warn_count} explanation"] = (
                        "HugePages are allocated but smaller than the IRIS shared memory footprint. "
                        "The portion of shared memory that does not fit in HugePages falls back to "
                        "regular 4 KB pages, which can be swapped out. Increase vm.nr_hugepages so "
                        "that HugePages cover at least the full IRIS shared memory segment."
                    )
                else:
                    pass_count += 1
                    hugepage_message = f"HugePages is set"
                    # Sets the default size of huge pages to x megabytes.
                    if "hugetlbfs pagesize" in sp_dict:
                        # pagesize, pagesize_text = separate_int_and_text(sp_dict["hugetlbfs pagesize"])
                        hugepage_message += f" ({sp_dict['hugetlbfs pagesize']} {huge_page_size_kb} KB"
                    hugepage_message += f":"
                    sp_dict[f"pass {pass_count}"] = hugepage_message
                    sp_dict[f"pass {pass_count} explanation"] = (
                        "HugePages are configured. IRIS shared memory can use HugePages to reduce "
                        "page-table overhead and protect the shared memory segment from paging. Confirm "
                        "that the HugePages allocation covers the IRIS shared memory requirement with "
                        "sufficient headroom for configuration changes."
                    )

                    pass_count += 1
                    msg = f"Total memory is {int(sp_dict['memory MB']):,} MB. "
                    sp_dict[f"pass {pass_count}"] = msg

                    pass_count += 1
                    if int(sp_dict["memory MB"]) > 0:
                        msg = (
                            f"75% of total memory is {int(sp_dict['75pct memory MB']):,} MB. "
                            f"Shared memory is {sp_dict['shared memory MB']:,}, {round(sp_dict['shared memory MB'] / int(sp_dict['memory MB']) * 100):,}% of total memory."
                        )
                    else:
                        msg = "sp_dict['memory MB'] is zero!"
                        sp_dict[f"pass {pass_count}"] = msg

                    pass_count += 1
                    msg = (
                        f"Shared memory (globals+routines+gmheap+other) is {sp_dict['shared memory MB']:,} MB, hugepages is {sp_dict['hugepages MB']:,} MB, "
                        f"gap is {sp_dict['hugepages MB'] - sp_dict['shared memory MB']:,} MB. "
                        f"Shared memory is {round((sp_dict['shared memory MB']) / int(sp_dict['hugepages MB']) * 100):,}% of huge pages."
                    )
                    sp_dict[f"pass {pass_count}"] = msg

            if "kernel.shmmax" in sp_dict:
                if int(sp_dict["kernel.shmmax"]) == 18446744073692774399:
                    pass_count += 1
                    sp_dict[f"pass {pass_count}"] = f"Kernel shared memory limit is at default"
                    sp_dict[f"pass {pass_count} explanation"] = (
                        "kernel.shmmax controls the maximum size of a single shared memory segment. On "
                        "many modern Linux systems the default is effectively very large. If the default "
                        "is already larger than the IRIS shared memory requirement, no change is usually "
                        "needed."
                    )
                else:
                    if "hugepages MB" in sp_dict:
                        if int(sp_dict["kernel.shmmax"]) < sp_dict["hugepages MB"] * 1024 * 1024:
                            warn_count += 1
                            sp_dict[
                                f"warning {warn_count}"
                            ] = f"Kernel shared memory limit must be higher than hugepages."
                            sp_dict[f"warning {warn_count} explanation"] = (
                                "kernel.shmmax caps the size of a single shared memory segment. If it is "
                                "smaller than the HugePages allocation, IRIS cannot attach its full shared "
                                "memory segment at startup. Increase kernel.shmmax to at least the size of "
                                "the intended IRIS shared memory footprint."
                            )
                        else:
                            pass_count += 1
                            sp_dict[f"pass {pass_count}"] = f"Kernel shared memory limit is higher than hugepages"
                            sp_dict[f"pass {pass_count} explanation"] = (
                                "kernel.shmmax controls the maximum size of a single shared memory "
                                "segment. On many modern Linux systems the default is effectively very "
                                "large. If the default is already larger than the IRIS shared memory "
                                "requirement, no change is usually needed."
                            )

        # dirty_* parameters are not relevant if using async IO – which any IRIS-based install should be.
        # A better question is async io set?
        # if "vm.dirty_background_ratio" in sp_dict:
        #     if int(sp_dict["vm.dirty_background_ratio"]) > 5:
        #         warn_count += 1
        #         sp_dict[
        #             f"warning {warn_count}"] = f"dirty_background_ratio is {sp_dict['vm.dirty_background_ratio']}. InterSystems recommends setting this parameter to 5. This setting is the maximum percentage of active memory that can be filled with dirty pages before pdflush begins to write them."
        #     else:
        #         pass_count += 1
        #         sp_dict[f"pass {pass_count}"] = f"dirty_background_ratio is {sp_dict['vm.dirty_background_ratio']}"
        #
        # if "vm.dirty_ratio" in sp_dict:
        #     if int(sp_dict["vm.dirty_ratio"]) > 10:
        #         warn_count += 1
        #         sp_dict[
        #             f"warning {warn_count}"] = f"dirty_ratio is {sp_dict['vm.dirty_ratio']}. InterSystems recommends setting this parameter to 10. This setting is the maximum percentage of total memory that can be filled with dirty pages before processes are forced to write dirty buffers themselves during their time slice instead of being allowed to do more writes. These changes force the Linux pdflush daemon to write out dirty pages more often rather than queue large amounts of updates that can potentially flood the storage with a large burst of updates"
        #     else:
        #         pass_count += 1
        #         sp_dict[f"pass {pass_count}"] = f"dirty_ratio is {sp_dict['vm.dirty_ratio']}"

    # Debug

    # for key in sp_dict:
    #     print(f"{key} : {sp_dict[key]}")

    # Some tidy up if empty

    if "platform" not in sp_dict:
        sp_dict["platform"] = "N/A"
    if "shared memory calc" not in sp_dict:
        sp_dict["shared memory calc"] = ""
    if "shared memory MB" not in sp_dict:
        sp_dict["shared memory MB"] = 0
    hostname = "N/A"
    if "linux hostname" in sp_dict:
        hostname = sp_dict["linux hostname"]
    if "windows host name" in sp_dict:
        hostname = sp_dict["windows host name"]

    # Check filesystem usage - warn if Use% > 90%
    for key in list(sp_dict.keys()):
        if "filesystem df" in key and key != "filesystem df 0":  # Skip header row
            line = sp_dict[key]
            # Find the percentage value (e.g., "91%")
            match = re.search(r"(\d+)%", line)
            if match:
                use_percent = int(match.group(1))
                if use_percent > 90:
                    # Extract filesystem name (first column) and mount point (last column)
                    parts = line.split()
                    filesystem = parts[0] if parts else "Unknown"
                    mount_point = parts[-1] if parts else "Unknown"
                    warn_count += 1
                    sp_dict[
                        f"warning {warn_count}"
                    ] = f"Filesystem {filesystem} mounted on {mount_point} is {use_percent}% full"
                    sp_dict[f"warning {warn_count} explanation"] = (
                        f"The filesystem at {mount_point} is {use_percent}% full. If this filesystem "
                        "holds database files, journals, or the WIJ, running out of space will cause "
                        "IRIS to freeze or halt. Journals in particular can fill quickly under high "
                        "write load. Investigate what is consuming space and either free space or "
                        "expand the filesystem before it reaches 100%."
                    )

    # Build log

    log = f"System Summary for {sp_dict['customer']}\n\n"
    log += f"Hostname         : {hostname}\n"
    log += f"Instance         : {sp_dict['instance']}\n"

    log += f"Operating system : {sp_dict['operating system']}\n"
    log += f"Platform         : {sp_dict['platform']}\n"
    if sp_dict["operating system"] == "AIX":
        if "Number Of Processors" in sp_dict:
            log += f"No. Processors   : {sp_dict['Number Of Processors']}\n"
        if "AIX SMT enabled" in sp_dict:
            log += f"SMT enabled      : True\n"

            warn_count += 1
            sp_dict[f"recommend {recommend_count}"] = f"SMT in use check entitlement capacity (ec in vmstat)"
            if "entitlement" in sp_dict:
                sp_dict[f"recommend {recommend_count}"] += f': {sp_dict["entitlement"]}\n'

        if "AIX SMT" in sp_dict:
            log += f"SMT              : {sp_dict['AIX SMT']}\n"
        if "number cpus" in sp_dict:
            log += f"Logical CPUs     : {sp_dict['number cpus']}\n"
    else:
        if "number cpus" in sp_dict:
            log += f"CPUs             : {sp_dict['number cpus']}\n"
        log += cpu_topology_log_lines(sp_dict)
    log += f"Processor model  : {sp_dict['processor model']}\n"
    log += f"Memory           : {sp_dict['memory GB']} GB\n"
    log += f"Shared memory    : {sp_dict['shared memory calc']} = {int(sp_dict['shared memory MB']):,} MB\n"
    if "globals 8K MB" in sp_dict:
        log += f"Globals 8K       : {int(sp_dict['globals 8K MB']):,} MB\n"
        log += f"Globals 64K      : {int(sp_dict['globals 64K MB']):,} MB\n"
    log += f"Version          : {sp_dict['version string']}\n"
    log += f"Date collected   : {sp_dict['profile run']}\n"
    if "SystemMode" in sp_dict:
        log += f"System mode      : {sp_dict['SystemMode']}\n"

    first_pass = True
    for key in sp_dict:
        if "pass" in key and "app pass" not in key and not key.endswith(" explanation"):
            if first_pass:
                log += "\nPasses:\n"
                first_pass = False
            log += f"- {sp_dict[key]}\n"

    first_warning = True
    for key in sp_dict:
        if "warn" in key and "app warn" not in key and not key.endswith(" explanation"):
            if first_warning:
                log += "\nWarnings:\n"
                first_warning = False
            log += f"- {sp_dict[key]}\n"

    first_app_note = True
    for key in sp_dict:
        if ("app pass" in key or "app warn" in key) and not key.endswith(" explanation"):
            if first_app_note:
                log += "\nApplication specific notes:\n"
                first_app_note = False
            log += f"- {sp_dict[key]}\n"

    recommendations_count = False
    log += "\nRecommendations:\n"

    if not first_warning:
        log += f"- Review and fix warnings above\n"

    for key in sp_dict:
        if "recommend" in key and not key.endswith(" explanation"):
            recommendations_count = True
            log += f"- {sp_dict[key]}\n"

    if not recommendations_count and first_warning:
        log += f"- No recommendations\n"

    first_instance = True
    for key in sp_dict:
        if "up instance" in key:
            if first_instance:
                log += "\nAll instances on this host:\n"
                first_instance = False
            log += f"- {sp_dict[key]}\n"

    log += "\nStorage:\n"

    log += f"Current journal        : {sp_dict['current journal']}\n"
    log += f"Alternate journal      : {sp_dict['alternate journal']}\n"
    log += f"Days before purge      : {sp_dict['DaysBeforePurge']}\n"
    if "wijdir" in sp_dict:
        log += f"WIJ directory          : {sp_dict['wijdir']}\n"

    role_order = ["Primary Journal", "Alternate Journal", "WIJ"]
    role_lines = []

    # Database devices (indexed, may be multiple)
    i = 0
    while True:
        key = f"iris disk role Database {i}"
        if key not in sp_dict:
            break
        device = sp_dict[key]
        names = sp_dict.get(f"iris disk role Database {i} names", "")
        mount = sp_dict.get(f"iris_disk_role_mount Database {i}", "")
        mount_str = f"  ({mount})" if mount else ""
        names_str = f"  [{names}]" if names else ""
        role_lines.append(f"  {'Database':<22}: {device}{mount_str}{names_str}")
        i += 1

    # Single-device roles
    for role in role_order:
        key = f"iris disk role {role}"
        if key in sp_dict:
            device = sp_dict[key]
            mount = sp_dict.get(f"iris_disk_role_mount {role}", "")
            mount_str = f"  ({mount})" if mount else ""
            role_lines.append(f"  {role:<22}: {device}{mount_str}")
        else:
            if role == "WIJ":
                role_lines.append(f"  {role:<22}: not configured (installation directory)")

    has_db = any(f"iris disk role Database {j}" in sp_dict for j in range(10))
    has_role = any(f"iris disk role {r}" in sp_dict for r in role_order)
    if has_db or has_role:
        log += "\nIRIS disk roles (auto-detected):\n"
        log += "\n".join(role_lines) + "\n"

    log += "\nAdditional:\n"
    if "IRISSYS" in sp_dict:
        log += f"IRISSYS                : {sp_dict['IRISSYS']}\n"
    if "CACHESYS" in sp_dict:
        log += f"CACHESYS               : {sp_dict['CACHESYS']}\n"

    first_dev_mapper = True
    for key in sp_dict:
        if "dev mapper" in key:
            if first_dev_mapper:
                log += "\n/dev/mapper:\n"
                first_dev_mapper = False
            log += f"{sp_dict[key]}\n"

    first_filesystem = True
    for key in sp_dict:
        if "filesystem df" in key:
            if first_filesystem:
                log += "\nFilesystem (df):\n"
                first_filesystem = False
            log += f"{sp_dict[key]}\n"

    if "Estimated total IRIS shared memory" in sp_dict:
        log += f"\n--------------------------------------------------------------------------------------------------\n"
        log += f"**Estimated** total shared memory for IRIS 2022.1 and later: "
        log += f"{int(sp_dict['Estimated total IRIS shared memory']):,} (MB)\n\n"
        log += f'{sp_dict["Estimated total IRIS shared memory text"]}\n'

        if "hugepages MB" in sp_dict and "memory MB" in sp_dict:
            if sp_dict["hugepages MB"] < sp_dict["Estimated total IRIS shared memory"]:
                log += f"Warning:\n"
                log += f"Estimated shared memory is {sp_dict['Estimated total IRIS shared memory']:,} MB, "
                log += f"hugepages is {sp_dict['hugepages MB']:,} MB\n\n"

            log += f"Total memory is {int(sp_dict['memory MB']):,} MB.\n"
            if int(sp_dict["memory MB"]) > 0:
                log += (
                    f"75% of total memory is {int(sp_dict['75pct memory MB']):,} MB. "
                    f"Estimated shared memory is {sp_dict['Estimated total IRIS shared memory']:,}, "
                    f"{round(sp_dict['Estimated total IRIS shared memory'] / int(sp_dict['memory MB']) * 100):,}% "
                    f"of total memory.\n"
                )
            else:
                "int(sp_dict['memory MB']) is zero!"
            log += (
                f"Estimated shared memory (globals+routines+gmheap+other) is {sp_dict['Estimated total IRIS shared memory']:,} MB"
                f", hugepages is {sp_dict['hugepages MB']:,} MB, "
                f"gap is {sp_dict['hugepages MB'] - sp_dict['Estimated total IRIS shared memory']:,} MB. "
                f"Shared memory is "
                f"{round((sp_dict['Estimated total IRIS shared memory']) / int(sp_dict['hugepages MB']) * 100):,}"
                f"% of huge pages.\n"
            )
            if "Shared memory segment total" in sp_dict:
                log += (
                    f"Current shared memory (from ipcs -m) is "
                    f"{int(sp_dict['Shared memory segment total']/1024/1024):,} MB"
                    f", hugepages is {sp_dict['hugepages MB']:,} MB, "
                    f"gap is {sp_dict['hugepages MB'] - int(sp_dict['Shared memory segment total']/1024/1024):,} MB. "
                    f"Shared memory is "
                    f"{round((int(sp_dict['Shared memory segment total']/1024/1024))/int(sp_dict['hugepages MB']) * 100):,}"
                    f"% of huge pages.\n\n"
                )
            else:
                log += f"Current shared memory (from ipcs -m) is not available\n"

            log += f"Note:\n"
            log += f"Estimated shared memory only accounts for IRIS.\n"
            log += f"JVM does NOT use hugepages by default. e.g. for JRports. JVM use of hugepages is not recommended with IRIS.\n\n"
            log += (
                f"--------------------------------------------------------------------------------------------------\n"
            )
            log += f"Confirm Huge Pages setting on the first IRIS startup. Especially for instances with low RAM."
            log += f" Adjust global buffers down if needed.\n"
            log += f"Start IRIS with all your CPF parameters set to desired values without HugePages allocated, record "
            log += f"the total shared memory segment size from the messages.log,\nand then use that as the figure for "
            log += f"calculating/allocating HugePages and then restart IRIS.\n"
            log += (
                f"--------------------------------------------------------------------------------------------------\n"
            )

    first_shared_memory = True
    for key in sp_dict:
        if "Shared memory ipcs" in key:
            if first_shared_memory:
                log += "\nShared memory from ipcs -m (FYI does not directly relate to hugepages):\n"
                first_shared_memory = False
            log += f"{sp_dict[key]}\n"

    # What this means section — plain-English explanation for every item that has one
    explanation_groups = [
        ("Warnings", "warn", "app warn"),
        ("Passes", "pass", "app pass"),
        ("Application notes", "app warn", "app pass"),
        ("Recommendations", "recommend", None),
    ]

    # Collect all keys that have explanations, preserving document order
    explanation_lines = []
    seen_keys = set()
    for key in sp_dict:
        if key.endswith(" explanation"):
            base_key = key[: -len(" explanation")]
            if base_key not in seen_keys and base_key in sp_dict:
                seen_keys.add(base_key)
                explanation_lines.append((sp_dict[base_key], sp_dict[key]))

    if explanation_lines:
        log += "\n\n--------------------------------------------------------------------------------------------------\n"
        log += "What this means:\n"
        log += "--------------------------------------------------------------------------------------------------\n"
        log += "\n"
        log += "These explanations are general guidance for InterSystems IRIS and Linux environments.\n"
        log += "They are not universal recommendations. Validate changes against the application workload,\n"
        log += "IRIS version, operating system, storage platform, and support requirements before\n"
        log += "implementation.\n"
        log += "--------------------------------------------------------------------------------------------------\n"
        for item_text, explanation in explanation_lines:
            log += f"\n- {item_text}\n"
            # Wrap explanation at ~90 chars with indentation
            words = explanation.split()
            line = "  → "
            for word in words:
                if len(line) + len(word) + 1 > 94:
                    log += line + "\n"
                    line = "    " + word + " "
                else:
                    line += word + " "
            if line.strip():
                log += line.rstrip() + "\n"

    log += "\nEnd of report."

    yaspe_yaml = "yaspe:\n"
    yaspe_yaml += f"  Site: {sp_dict['customer'].replace(':','-')}\n"
    yaspe_yaml += f"  Hostname: {hostname}\n"
    yaspe_yaml += f"  Instance: {sp_dict['instance']}\n"

    yaspe_yaml += f"  Operating system: {sp_dict['operating system']}\n"
    yaspe_yaml += f"  Platform: {sp_dict['platform']}\n"
    if "number cpus" in sp_dict:
        yaspe_yaml += f"  CPUs: {sp_dict['number cpus']}\n"
    yaspe_yaml += cpu_topology_yaml(sp_dict)

    yaspe_yaml += f"  Processor model: {sp_dict['processor model'].replace(':','-')}\n"
    yaspe_yaml += f"  Memory: {sp_dict['memory GB']} GB\n"
    yaspe_yaml += f"  Shared memory: {sp_dict['shared memory calc']} = {int(sp_dict['shared memory MB']):,} MB\n"
    yaspe_yaml += f"  Version: {sp_dict['version string'].replace(':','-')}\n"
    yaspe_yaml += f"  Date collected: {sp_dict['profile run'].replace(':','-')}\n"

    return log, yaspe_yaml
