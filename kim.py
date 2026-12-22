#!/usr/bin/env python3
"""КИМ 09.02.06-1-2027. Только для выделенных учебных ВМ."""
import argparse
from contextlib import ExitStack
import json
from ipaddress import IPv4Interface, IPv4Network
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid

ISP, H, B, F, S, C, R = ROLES = "isp hq-rtr br-rtr br-fw hq-srv hq-cli br-srv".split()
PORTS = dict(zip(ROLES, ["internet hq br", "isp trunk", "isp fw", "rtr srv",
                         "lan", "lan", "lan"]))
STEPS = {1: ROLES, 2: [ISP], 3: [S,R,H,B], 4: [H,S,C], 5: [S,R],
         6: [H,B], 7: [H,B,F], 8: [H,B], 9: [H,C], 10: [S], 11: ROLES}
HQ_TAGS = {100:H,200:"gwC",999:"mgmt"}
ACCESS = {S:100,C:200}
DOMAIN = "au-team.irpo"
SEGMENTS = [
    ("docker", "wanH", "172.16.1.0/28"),
    ("web", "wanB", "172.16.2.0/28"),
    (H, S, "192.168.10.0/27"),
    ("gwC", C, "192.168.20.0/28"),
    ("mgmt", None, "192.168.30.0/29"),
    (B, "fw", "192.168.50.0/30"),
    (F, R, "192.168.40.0/28"),
    ("greH", "greB", "10.10.10.0/30"),
]
LABEL = {"docker":"ISP к HQ-RTR (docker)", "web":"ISP к BR-RTR (web)",
         "wanH":"HQ-RTR к ISP", "wanB":"BR-RTR к ISP",
         H:"HQ-RTR, шлюз VLAN 100", "gwC":"HQ-RTR, шлюз VLAN 200",
         "mgmt":"HQ-RTR, шлюз VLAN 999",
         B:"BR-RTR к BR-FW", "fw":"BR-FW к BR-RTR", F:"BR-FW, шлюз BR-SRV",
         S:"HQ-SRV (DNS)", C:"HQ-CLI", R:"BR-SRV",
         "greH":"GRE на HQ-RTR", "greB":"GRE на BR-RTR"}
DNS_NAMES = (H,B,F,S,C,R,"docker","web")
DEFAULTS = {key: IPv4Interface(f"{net[i]}/{net.prefixlen}")
            for a,b,subnet in SEGMENTS for net in [IPv4Network(subnet)]
            for i,key in enumerate((a,b),1) if key is not None}
PRIVATE = tuple(map(IPv4Network, ("10.0.0.0/8","172.16.0.0/12","192.168.0.0/16")))


def fail(msg):
    raise SystemExit(msg)


def put(path, data, mode="600"):
    return f"""tmp=$(mktemp {path}.XXXXXX)
cat > "$tmp" <<'END_KIM'
{data.strip()}
END_KIM
chmod {mode} "$tmp"
mv -f "$tmp" {path}
"""


def service(name, command, oneshot=False):
    opts = "Type=oneshot\nRemainAfterExit=yes" if oneshot else "Restart=on-failure"
    unit = f"""[Unit]
After=network-online.target
Wants=network-online.target
[Service]
{opts}
ExecStart={command}
[Install]
WantedBy=multi-user.target"""
    return put("/etc/systemd/system/"+name+".service",unit,"644")+f"""systemctl daemon-reload
systemctl enable {name}
systemctl restart {name}
systemctl is-active {name}
"""


def network(r, p, n, addr):
    def link(dev, address, gw=None, tag=None, parent=None):
        out = f"    {dev}:\n"
        if tag is not None:
            out += f"      id: {tag}\n      link: {parent}\n"
        if address is None:
            return out+"      dhcp4: true\n"
        out += f"      addresses: [{address}]\n"
        if gw:
            out += f"""      routes:
        - to: default
          via: {gw}
      nameservers:
        addresses: [77.88.8.8]
"""
        return out
    def trunk(dev):
        return f"    {dev}:\n      dhcp4: false\n      dhcp6: false\n      link-local: []\n"

    renderer = "NetworkManager" if r == C else "networkd"
    y = f"network:\n  version: 2\n  renderer: {renderer}\n  ethernets:\n"
    if r == ISP:
        y += f"    {p[0]}:\n      dhcp4: true\n" if n == 2 else f"    {p[0]}: {{}}\n"
        y += link(p[1],addr["docker"])+link(p[2],addr["web"])
    elif r in (H,B):
        local,remote,gw,tun = (("wanH","wanB","docker","greH") if r == H
                               else ("wanB","wanH","web","greB"))
        y += link(p[0],addr[local],addr[gw].ip)
        if r == H:
            y += trunk(p[1])
            if n >= 4:
                y += "  vlans:\n"
                for tag,key in HQ_TAGS.items():
                    y += link(f"v{tag}",addr[key],tag=tag,parent=p[1])
        else:
            y += link(p[1],addr[B])
        if n == 6:
            y += f"""  tunnels:
    gre27:
      mode: gre
      ttl: 64
      local: {addr[local].ip}
      remote: {addr[remote].ip}
      addresses: [{addr[tun]}]
      mtu: 1476
"""
    elif r == F:
        y += link(p[0],addr["fw"],addr[B].ip)+link(p[1],addr[F])
    elif r in ACCESS and n >= 4:
        tag = ACCESS[r]
        y += trunk(p[0])+"  vlans:\n"
        y += link(f"v{tag}",None if r == C and n == 9 else addr[r],
                  addr[HQ_TAGS[tag]].ip,tag,p[0])
    else:
        y += link(p[0],addr[r],addr[{S:H,C:"gwC",R:F}[r]].ip)
    return y


def check_vlans(r,p,n,addr):
    if n < 4 or r not in (H,S,C):
        return ""
    parent = p[1] if r == H else p[0]
    tags = HQ_TAGS if r == H else {ACCESS[r]:r}
    checks = ""
    for tag in tags:
        checks += f"""ip -d link show dev v{tag}
ip -br link show dev v{tag}
detail=$(ip -o -d link show dev v{tag})
if [[ "$detail" != *"v{tag}@{parent}:"* || "$detail" != *" id {tag} "* ]]; then
    echo "Проверь тег VLAN {tag} и привязку к {parent}."
    exit 1
fi
"""
    attempts = 30 if n == 9 else 10
    # NetworkManager can create the VLAN asynchronously after netplan apply.
    ready = [f'ip -o -4 addr show dev v{tag} 2>/dev/null | grep -F " inet {addr[key]} " >/dev/null'
             for tag,key in tags.items()]
    ready.append(f'[[ -z "$(ip -o -4 addr show dev {parent} scope global)" ]]')
    if r in ACCESS:
        tag = ACCESS[r]
        gw = addr[HQ_TAGS[tag]].ip
        ready.append(f'[[ "$(ip -4 route show default dev v{tag}) " == *"via {gw} "* ]]')
    condition = " &&\n       ".join(ready)
    hint = ("Проверь DHCP на HQ-RTR и MAC v200 из пункта 4." if n == 9 else
            "Проверь привязку адаптеров и активные сетевые профили Ubuntu.")
    return f"""ready=no
for ((i=0; i<{attempts}; i++)); do
    if {condition}; then
        ready=yes
        break
    fi
    sleep 1
done
ip -br -4 addr
ip -4 route
if [[ "$ready" != yes ]]; then
    echo "Настройки применены, но IPv4 или маршрут не совпадает. {hint}"
    exit 1
fi
"""+checks


def configure_network(r,p,n,addr):
    # A complete replacement is intentional only on a fresh isolated VM.
    out = """command -v netplan
mkdir -p "$backup/netplan"
cp -a /etc/netplan/. "$backup/netplan/"
shopt -s nullglob
mkdir -p "$backup/previous"
for file in /etc/netplan/*.yaml; do mv "$file" "$backup/previous/"; done
"""
    out += put("/etc/netplan/90-kim.yaml",network(r,p,n,addr))
    out += """if ! netplan generate || ! netplan apply; then
    mv /etc/netplan/90-kim.yaml "$backup/failed.yaml"
    cp -a "$backup/netplan/." /etc/netplan/
    netplan apply
    exit 1
fi
ip -br -4 addr
ip route
"""
    if r in (ISP,H,B,F):
        out += put("/etc/sysctl.d/90-kim.conf","net.ipv4.ip_forward=1")
        out += "sysctl -p /etc/sysctl.d/90-kim.conf\n"
    return out+check_vlans(r,p,n,addr)


def nat(r,wan,addr):
    keys = {ISP:["docker","web"], H:[H,"gwC","mgmt"], B:[F,B]}[r]
    script = "#!/bin/bash\nset -eu\n"
    for key in keys:
        src = addr[key].network
        args = f"POSTROUTING -s {src} -o {wan} -j MASQUERADE"
        script += f"iptables -t nat -C {args} 2>/dev/null || iptables -t nat -A {args}\n"
    return ("command -v iptables\n"+put("/usr/local/sbin/kim-nat",script,"700")
            +service("kim-nat","/usr/local/sbin/kim-nat",True)+"iptables -t nat -S\n")


def account(r):
    user = "sshuser" if r in (S,R) else "net_admin"
    uid = " -u 2027" if user == "sshuser" else ""
    out = f"""command -v visudo
if ! id {user} >/dev/null 2>&1; then
    useradd -m -s /bin/bash{uid} {user}
fi
"""
    if uid:
        out += '[[ $(id -u sshuser) == 2027 ]] || { echo "UID не совпадает"; exit 1; }\n'
    return out + f"""printf '%s:%s\\n' {user} "$secret" | chpasswd
echo '{user} ALL=(ALL:ALL) NOPASSWD: ALL' > "$backup/sudo.new"
visudo -cf "$backup/sudo.new"
install -m 440 "$backup/sudo.new" /etc/sudoers.d/90-kim
id {user}
sudo -u {user} sudo -n id
"""


def ssh(port):
    return """id sshuser
command -v sshd
mkdir -p /run/sshd
""" + put("/etc/issue.kim","Authorized access only","644")+put("/etc/ssh/sshd_config.d/00-kim.conf",f"""Port {port}
AllowUsers sshuser
MaxAuthTries 2
Banner /etc/issue.kim
PasswordAuthentication yes
PermitRootLogin no""")+f"""sshd -t
sshd -T | grep -E '^(port|allowusers|maxauthtries|banner|passwordauthentication) '
[[ $(sshd -T | grep '^port ') == 'port {port}' ]]
[[ $(sshd -T | grep '^allowusers ') == 'allowusers sshuser' ]]
if systemctl is-active --quiet ssh.socket || systemctl is-enabled --quiet ssh.socket; then
    systemctl disable --now ssh.socket
fi
systemctl daemon-reload
systemctl enable ssh.service
systemctl restart ssh.service
ss -lnt 'sport = :{port}' | grep ':{port} '
"""


def ospf(r,p,addr):
    cfg = "frr defaults traditional\nhostname "+r+"\nservice integrated-vtysh-config\n"
    if r != F:
        cfg += """interface gre27
 ip ospf area 0.0.0.0
 ip ospf network point-to-point
 ip ospf authentication message-digest
 ip ospf message-digest-key 1 md5 $secret
!
"""
    if r in (B,F):
        cfg += f"interface {p[1] if r == B else p[0]}\n ip ospf area 0.0.0.0\n!\n"
    passive = ["v100","v200","v999"] if r == H else ([p[1]] if r == F else [])
    for dev in passive:
        cfg += f"interface {dev}\n ip ospf area 0.0.0.0\n ip ospf passive\n!\n"
    cfg += f"router ospf\n ospf router-id {addr[r].ip}\n!\n"
    return """command -v vtysh
grep -q '^ospfd=' /etc/frr/daemons
sed -i 's/^ospfd=.*/ospfd=yes/' /etc/frr/daemons
""" + put("/etc/frr/frr.conf",cfg,"640").replace("'END_KIM'","END_KIM")+"""chown frr:frr /etc/frr/frr.conf
systemctl enable frr
systemctl restart frr
systemctl is-active frr
sleep 3
vtysh -c 'show ip ospf neighbor'
vtysh -c 'show ip route ospf'
"""


def dhcp_ranges(addr):
    net = addr["gwC"].network
    start = net[1]
    for stop in sorted([addr["gwC"].ip,addr[C].ip,net.broadcast_address]):
        if start < stop:
            yield f"dhcp-range={start},{stop-1},{net.netmask},8h"
        start = stop+1


def dnsmasq(n,mac,addr):
    if n == 9:
        ranges = "\n".join(dhcp_ranges(addr))
        if not ranges:
            fail("Для DHCP нужна более крупная подсеть")
        cfg = f"""port=0
interface=v200
bind-interfaces
dhcp-authoritative
{ranges}
dhcp-host={mac},{addr[C].ip},hq-cli
dhcp-option=3,{addr["gwC"].ip}
dhcp-option=6,{addr[S].ip}
dhcp-option=15,{DOMAIN}"""
    else:
        cfg = f"""listen-address={addr[S].ip}
bind-interfaces
no-resolv
no-hosts
local=/{DOMAIN}/
server=77.88.8.8
"""
        for name in DNS_NAMES:
            ip = addr[name].ip
            cfg += f"host-record={name}.{DOMAIN},{ip}\n" if name in (S,R) else f"address=/{name}.{DOMAIN}/{ip}\n"
    file = f"/etc/kim{n}.conf"
    return ("command -v dnsmasq\n"+put(file,cfg,"644")+f"dnsmasq --test -C {file}\n"
            +service(f"kim{n}",f"/usr/sbin/dnsmasq -k -C {file}")+"ss -lun\n")


def build(r,n,p,mac,zone,addr=DEFAULTS,port=2027):
    if r not in STEPS.get(n,[]):
        fail("Эта машина не участвует в пункте")
    if n == 1 or (n == 9 and r == C) or n in (2,4,6):
        out = configure_network(r,p,n,addr)
        if n == 1:
            host = r+"."+DOMAIN
            out += f"""hostnamectl set-hostname {host}
sed -i '/^127\\.0\\.1\\.1[[:space:]]/d' /etc/hosts
echo '127.0.1.1 {host} {r}' >> /etc/hosts
hostname -f
"""
        if n == 2:
            out += nat(r,p[0],addr)
        return out
    if n == 3:
        return account(r)
    if n == 5:
        return ssh(port)
    if n == 7:
        return ospf(r,p,addr)
    if n == 8:
        return nat(r,p[0],addr)
    if n in (9,10):
        return dnsmasq(n,mac,addr)
    return f"timedatectl set-timezone {zone}\ntimedatectl\n"



TITLES = ["", "Имена и IPv4", "Интернет на ISP", "Пользователи",
          "VLAN", "SSH", "GRE", "OSPF", "NAT офисов", "DHCP", "DNS", "Часовой пояс"]
WIRES = {ISP:["интернет","HQ-RTR","BR-RTR"], H:["ISP","HQ-NET (VLAN 100, 200, 999)"],
         B:["ISP","BR-FW"], F:["BR-RTR","BR-SRV"],
         S:["HQ-NET (VLAN 100)"], C:["HQ-NET (VLAN 200)"], R:["BR-FW"]}
FIELDS = {
    (ISP,1): ("docker","web"), (H,1): ("docker","wanH"), (B,1): ("web","wanB",B),
    (F,1): (B,"fw",F), (S,1): (H,S), (C,1): ("gwC",C), (R,1): (F,R),
    (H,4): (H,"gwC","mgmt"),
    (H,6): ("wanB","greH"), (B,6): ("wanH","greB"),
    (B,8): (F,), (H,9): (C,S), (S,10): (B,F,C,R,"docker","web"),
}
STATE = Path("/root/.kim27-menu.json")
SAVED = Path("/root/.kim27-ports")
PROGRESS = Path("/root/.kim27-step")


def ask(label,default="",valid=bool):
    while True:
        prompt = label+(f" [{default}]" if default != "" else "")+" > "
        ans = input(prompt).strip() or str(default)
        if valid(ans):
            return ans
        print("Проверь ввод и попробуй ещё раз.")


def choose(label, items, names, default=""):
    for key in items:
        print(f"  {key:2}  {names[key]}")
    return int(ask(label,default,lambda v:v in {str(k) for k in items}))


def needs_ports(r,n):
    return n in (1,2,4,6,8) or (n == 7 and r != H) or (n == 9 and r == C)


def port_num(value):
    if not re.fullmatch(r"[0-9]{1,5}",str(value)) or not 1 <= int(value) <= 65535:
        raise ValueError("Порт должен быть от 1 до 65535")
    return int(value)


def parse_address(key, text, known):
    value = IPv4Interface(text)
    net = value.network
    if not any(net.subnet_of(block) for block in PRIVATE):
        raise ValueError("Нужен частный IPv4 из 10/8, 172.16/12 или 192.168/16")
    if net.prefixlen > 30 or value.ip in (net.network_address,net.broadcast_address):
        raise ValueError("Укажи адрес устройства, без адреса сети или broadcast. Маска до /30")
    if key in (C,"gwC") and net.prefixlen > 29:
        raise ValueError("Для DHCP нужны адреса кроме шлюза и клиента. Укажи /29 или крупнее")
    for a,b,_ in SEGMENTS:
        if key in (a,b):
            pair = (a,b)
            break
    for other,v in known.items():
        if other == key:
            continue
        if value.ip == v.ip:
            raise ValueError("Этот IP уже занят: "+LABEL[other])
        if other in pair and net != v.network:
            raise ValueError(f"Нужна общая подсеть с {LABEL[other]} ({v.network})")
        if other not in pair and net.overlaps(v.network):
            raise ValueError(f"Подсеть пересекается с {LABEL[other]} ({v.network})")
    return value


def suggested(key,known):
    if key in known:
        return known[key]
    for a,b,_ in SEGMENTS:
        if key in (a,b):
            peer = known.get(b if key == a else a)
            if peer:
                idx = 1 if key == a else 2
                net = peer.network
                ip = net[idx] if net[idx] != peer.ip else net[3-idx]
                return IPv4Interface(f"{ip}/{net.prefixlen}")
    return DEFAULTS[key]


def addresses(r,n,known):
    keys = FIELDS.get((r,n),())
    if not keys:
        return known
    print("Вводи IP устройства с маской, например 172.16.5.1/28.")
    print("Если вводишь только IP, останется маска из скобок.")
    while True:
        updated = {k:v for k,v in known.items() if k not in keys}
        for key in keys:
            hint = known.get(key) or suggested(key,updated)
            while True:
                answer = ask(LABEL[key],hint)
                if "/" not in answer:
                    answer += f"/{hint.network.prefixlen}"
                try:
                    updated[key] = parse_address(key,answer,updated)
                    break
                except ValueError as exc:
                    print(exc)
                    if input("Enter — исправить IP, 0 — заново весь пункт > ").strip()=="0":
                        break
            if key not in updated:
                break
        else:
            return updated


def read_state():
    if sys.platform != "linux" or os.geteuid() != 0:
        return {}
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    if SAVED.exists():
        role,*ports = SAVED.read_text().split()
        last = int(PROGRESS.read_text()) if PROGRESS.exists() else 0
        return dict(role=role,ports=ports,step=last,
                    ip={k:str(DEFAULTS[k]) for (r,n),keys in FIELDS.items()
                        if r == role and n <= last for k in keys})
    return {}


def write_state(r,n,p,known,port,mac,zone):
    data = dict(role=r,step=n,ports=p,ip={k:str(v) for k,v in known.items()},
                port=port,mac=mac,zone=zone,layout="hq-net")
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data)+"\n",encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(STATE)


def vm_uuid(root):
    path = root/"sys/class/dmi/id/product_uuid"
    value = uuid.UUID(path.read_text().strip())
    if not value.int:
        fail("VMware не выдал UUID. Проверь настройки копии.")
    return value.hex


def vm_macs(root):
    macs = []
    for dev in sorted((root/"sys/class/net").iterdir()):
        if (dev/"device").exists() and (dev/"address").is_file():
            macs.append((dev/"address").read_text().strip().lower())
    if not macs or len(macs)!=len(set(macs)):
        fail("Проверь сетевые адаптеры VMware и их MAC.")
    return macs


def clone_status(root):
    parent = root/"root/.kim27-template.json"
    done = root/"root/.kim27-clone.json"
    if done.exists():
        info = json.loads(done.read_text())
        if info["vm"] != vm_uuid(root):
            fail("Эта копия сделана с уже подготовленного клона. Используй чистый исходник.")
        boot = (root/"proc/sys/kernel/random/boot_id").read_text().strip()
        return "reboot" if info["boot"]==boot else "ready"
    if not parent.exists():
        return "unknown"
    info = json.loads(parent.read_text())
    if info["vm"]==vm_uuid(root):
        return "parent"
    if set(info["macs"]).intersection(vm_macs(root)):
        fail("MAC совпал с исходной ВМ. Выключи копию и проверь адаптеры в VMware.")
    return "copy"


def check_clean(root):
    for name in (".kim27-menu.json",".kim27-step",".kim27-ports"):
        if (root/"root"/name).exists():
            fail("Есть данные заданий. Возьми снимок до пункта 1. Настройки не сброшены.")


def mark_template(root):
    check_clean(root)
    if clone_status(root) not in ("unknown","parent"):
        fail("Шаблон уже скопирован. Используй исходную ВМ.")
    marker = root/"root/.kim27-template.json"
    if not marker.exists():
        info = dict(vm=vm_uuid(root),macs=vm_macs(root))
        with tempfile.TemporaryDirectory(dir=marker.parent) as tmp:
            src = Path(tmp)/"source"
            src.write_text(json.dumps(info))
            src.chmod(0o600)
            os.replace(src,marker)
    print("Исходник отмечен. Выключи его через sudo poweroff и создай все копии.")


def prepare_copy(root):
    check_clean(root)
    status = clone_status(root)
    if status not in ("copy","unknown"):
        fail("Это исходник или уже подготовленная ВМ. Повторная замена отменена.")
    info = dict(vm=vm_uuid(root),boot=(root/"proc/sys/kernel/random/boot_id").read_text().strip())
    vm_macs(root)
    mid = root/"etc/machine-id"
    dbus = root/"var/lib/dbus/machine-id"
    ssh = root/"etc/ssh"
    if mid.is_symlink() or not mid.is_file() or mid.is_mount():
        fail("Нестандартный /etc/machine-id. Обратись к администратору стенда.")
    if dbus.is_symlink() and dbus.resolve()!=mid.resolve():
        fail("Неизвестная ссылка D-Bus. Проверь настройки образа.")
    if ssh.is_symlink() or list(ssh.glob("ssh_host_*-cert.pub")):
        fail("Нестандартные ключи или сертификаты сервера. Нужна проверка администратора.")
    pairs = []
    for host in sorted(ssh.glob("ssh_host_*_key")):
        alg = host.name[len("ssh_host_"):-len("_key")]
        if alg not in ("ed25519","ecdsa","rsa"):
            fail("Нестандартный тип ключа SSH. Остановлено до изменений.")
        pairs.append((host,alg))
    new_id = uuid.uuid4().hex+"\n"
    if new_id.strip()==mid.read_text().strip():
        fail("Не удалось создать уникальный machine-id.")
    with ExitStack() as stack:
        # Stage each file on the same filesystem as its destination.
        changes = []
        def stage(dst):
            if dst.is_symlink() or (dst.exists() and not dst.is_file()):
                fail("Необычный тип файла: "+str(dst))
            tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=dst.parent)))
            src = tmp/dst.name
            old = tmp/"previous"
            if dst.exists():
                os.link(dst,old)
            changes.append((src,dst,old))
            return src

        for host,alg in pairs:
            key = stage(host)
            pub = stage(host.with_suffix(".pub"))
            subprocess.run(["ssh-keygen","-q","-t",alg,"-N","","-f",str(key)],check=True)
            generated = key.with_suffix(".pub")
            os.replace(generated,pub)
            key.chmod(0o600)
            pub.chmod(0o644)
            subprocess.run(["ssh-keygen","-lf",str(pub)],stdout=subprocess.DEVNULL,check=True)
        for dst in [mid]+([dbus] if dbus.exists() and not dbus.is_symlink() else []):
            src = stage(dst)
            src.write_text(new_id)
            src.chmod(0o644)
        marker = stage(root/"root/.kim27-clone.json")
        marker.write_text(json.dumps(info))
        marker.chmod(0o600)
        installed = []
        try:
            for src,dst,old in changes:
                os.replace(src,dst)
                installed.append((dst,old))
            if mid.read_text()!=new_id or (dbus.exists() and dbus.read_text()!=new_id):
                fail("Не удалось проверить machine-id.")
        except BaseException:
            for dst,old in reversed(installed):
                if old.exists():
                    os.replace(old,dst)
                else:
                    dst.unlink()
            raise
    print("Копия подготовлена. Обновлён machine-id. Пар ключей SSH обновлено:",len(pairs))
    print("Сейчас выполни sudo reboot. После перезагрузки снова запусти sudo python3 ~/kim.py.")


def require_vm_console():
    if sys.platform!="linux" or os.geteuid()!=0 or not sys.stdin.isatty():
        fail("Запусти с sudo из консоли Ubuntu в VMware.")
    if os.getenv("SSH_CONNECTION") or os.getenv("SSH_TTY"):
        fail("Используй только локальную консоль ВМ.")
    if not re.search(r'^ID="?ubuntu"?$',Path("/etc/os-release").read_text(),re.M):
        fail("Подготовка предусмотрена только для Ubuntu.")
    if "vmware" not in Path("/sys/class/dmi/id/sys_vendor").read_text().lower():
        fail("VMware не обнаружена. Подготовка отменена.")


def clone_menu(state,interactive,apply):
    print("0. Только для новой серверной копии VMware до назначения роли.")
    print("Будут заменены machine-id и стандартные ключи хоста SSH, если они есть.")
    print("Пользовательские ключи, пароли, IP и роль не изменяются. Затем понадобится sudo reboot.")
    if state:
        fail("Задания уже начаты. Не подготавливай эту ВМ повторно.")
    if interactive:
        apply = ask("1 — подготовить копию, Enter — выйти","выход",
                    lambda v:v in ("1","выход"))=="1"
    if not apply:
        return
    require_vm_console()
    root = Path("/")
    status = clone_status(root)
    if status=="parent":
        fail("Это исходник. Пропусти пункт 0.")
    if status=="reboot":
        fail("Копия уже подготовлена. Выполни sudo reboot.")
    if status=="ready":
        print("Копия уже подготовлена. Переходи к пункту 1.")
        return
    subprocess.run(["ip","-br","link"],check=True)
    if status=="unknown":
        print("Метки template нет. Отличить исходник от копии автоматически невозможно.")
    else:
        print("UUID и MAC отличаются от исходника.")
    if input("Убедись, что это свежая копия со снимком. Для замены введи CLONE > ").strip()!="CLONE":
        fail("Отменено.")
    prepare_copy(root)



def wizard(state):
    print("\nКИМ 2027 · 7 ВМ · Общий сегмент HQ-NET")
    print("Enter оставляет значение в скобках. Ctrl+C — выход.")
    if state:
        r = state["role"]
        print("Машина:",r.upper()," · последний выполненный пункт:",state["step"])
    else:
        roles = {0:"Подготовка новой серверной копии VMware"}
        roles.update({i:r.upper() for i,r in enumerate(ROLES,1)})
        choice = choose("0 для копии или номер машины",roles,roles)
        if choice==0:
            return argparse.Namespace(step=0,apply=False)
        r = ROLES[choice-1]
    steps = [k for k in STEPS if r in STEPS[k]]
    last = state.get("step",0)
    nxt = next((k for k in steps if k > last),steps[-1])
    print("Задания для",r.upper())
    n = choose("Номер пункта",steps,TITLES,nxt)
    ports = []
    if needs_ports(r,n):
        if state:
            ports = state["ports"]
            print("Адаптеры:",dict(zip(WIRES[r],ports)))
        else:
            import shutil
            if shutil.which("ip"):
                subprocess.run(["ip","-br","link"])
            print("Введи имена интерфейсов по MAC в VMware, например ens33.")
            for wire in WIRES[r]:
                ports.append(ask("Адаптер к "+wire,"",
                                 lambda v:v not in ports and bool(re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,14}",v))))
    return argparse.Namespace(role=r,step=n,ports=ports,zone=None,mac=None,apply=False)


def menu_options(args,state,known,port):
    r,n = args.role,args.step
    if r in (H,S,C) and n in (1,4,9):
        print("VMware: в HQ-NET подключи HQ-RTR (адаптер 2), HQ-SRV и HQ-CLI (адаптер 1).")
        if n==4:
            print("Порядок пункта 4: HQ-RTR → HQ-SRV (v100) → HQ-CLI (v200).")
            if r in ACCESS:
                print(f"Перенос IPv4 и шлюза на v{ACCESS[r]} поверх {args.ports[0]}.")
        elif n==9:
            print("Сначала настрой DHCP на HQ-RTR, затем получи адрес на HQ-CLI через v200.")
    known = addresses(r,n,known)
    if n == 5:
        while True:
            try:
                port = port_num(ask("Порт SSH по заданию",port))
                break
            except ValueError as exc:
                print(exc)
    if n == 9 and r == H:
        args.mac = ask("MAC с HQ-CLI (ip -br link show v200)",state.get("mac") or "",
                       lambda s:bool(re.fullmatch(r"(?:[a-fA-F0-9]{2}:){5}[a-fA-F0-9]{2}",s)))
    if n == 11:
        args.zone = ask("Часовой пояс",state.get("zone") or "Europe/Moscow")
    print(f"\n{r.upper()} · {n}. {TITLES[n]}")
    for k,v in known.items():
        print(f"  {LABEL[k]}  {v}")
    if n == 5:
        print("  SSH",port)
    if args.mac or args.zone:
        print(" ",args.mac or args.zone)
    print("Enter — только показать команды. 1 — перейти к применению. 0 — выйти.")
    action = ask("Действие","просмотр",lambda v:v in ("просмотр","1","0"))
    if action=="0":
        raise SystemExit(0)
    args.apply = action=="1"
    return known,port


def main():
    if sys.argv[1:] == ["template"]:
        require_vm_console()
        mark_template(Path("/"))
        return
    if sys.argv[1:] in (["0"],["0","--apply"]):
        return clone_menu(read_state(),False,"--apply" in sys.argv)
    if sys.argv[1:] == ["check"]:
        import shutil
        print(Path("/etc/os-release").read_text() if Path("/etc/os-release").exists() else sys.platform)
        for cmd in ["netplan","ip","systemctl","sudo","iptables","vtysh","dnsmasq","sshd","dig","nmcli"]:
            print(cmd,shutil.which(cmd) or "нет в PATH")
        if shutil.which("ip"):
            subprocess.run(["ip","-br","link"])
            subprocess.run(["ip","-br","addr"])
            subprocess.run(["ip","route"])
        if sys.platform=="linux" and os.geteuid()==0:
            print("VMware:",{"parent":"исходник, пропусти пункт 0",
                  "unknown":"метки исходника нет","ready":"копия подготовлена",
                  "copy":"новая копия, выполни пункт 0","reboot":"выполни sudo reboot"}[clone_status(Path("/"))])
        return
    parser = argparse.ArgumentParser(description="Запусти без аргументов для меню. В командном режиме без --apply доступен только просмотр.")
    parser.add_argument("step",type=int,choices=STEPS)
    parser.add_argument("role",type=str.lower,choices=ROLES)
    parser.add_argument("ports",nargs="*",help="интерфейсы в порядке из README")
    parser.add_argument("--mac",help="MAC клиента для пункта 9 на HQ-RTR")
    parser.add_argument("--zone",help="часовой пояс для пункта 11")
    parser.add_argument("--apply",action="store_true")
    interactive = len(sys.argv)==1
    state = read_state()
    if state and state.get("role") not in ROLES:
        fail("Роль из прежней версии не используется. Выбери одну из семи ВМ нового стенда.")
    if state.get("role") in ACCESS and state.get("step",0)>=4 and state.get("layout")!="hq-net":
        fail("На этой ВМ уже применена прежняя схема VLAN. Верни снимок до пункта 4.")
    args = wizard(state) if interactive else parser.parse_args()
    if args.step==0:
        return clone_menu(state,True,False)
    r,n = args.role,args.step
    if state and state["role"] != r:
        fail("На этой машине уже выбрана роль "+state["role"])
    known = {}
    for key,text in state.get("ip",{}).items():
        known[key] = parse_address(key,text,known)
    port = port_num(state.get("port",2027))
    if interactive:
        known,port = menu_options(args,state,known,port)
    elif args.apply:
        for key in FIELDS.get((r,n),()):
            if key not in known:
                if any(v != DEFAULTS[k] for k,v in known.items()):
                    fail("Использован свой вариант. Запусти sudo python3 kim.py без аргументов.")
                known[key] = parse_address(key,str(DEFAULTS[key]),known)
    if r not in STEPS[n]:
        fail("Пункт для машин: "+" ".join(STEPS[n]))
    need_ports = needs_ports(r,n)
    p = args.ports
    if need_ports:
        if len(p) != len(PORTS[r].split()) or len(set(p)) != len(p):
            fail("Укажите разные интерфейсы: "+PORTS[r])
        for dev in p:
            if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,14}",dev) or dev in (
                    "lo","gre27","v100","v200","v999","br100","br200","br999","null","yes","no","true","false","on","off"):
                fail("Недопустимый интерфейс: "+dev)
    elif p:
        fail("Этот пункт запускается без интерфейсов")
    if n == 9 and r == H and not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}",args.mac or ""):
        fail("Нужен --mac с MAC-адресом HQ-CLI")
    if n == 11 and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)*",args.zone or ""):
        fail("Нужен --zone, например Europe/Moscow")
    script = """set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
umask 077
backup=$(mktemp -d /root/kim-XXXXXXXX)
echo "Копия конфигураций: $backup"
for item in /etc/{hostname,hosts,ssh,sudoers.d,frr,sysctl.d,systemd/system,issue.kim,kim9.conf,kim10.conf} /usr/local/sbin/kim-nat; do
    if [[ -e "$item" ]]; then cp -a --parents "$item" "$backup"; fi
done
"""
    if n == 3 or (n == 7 and r != F):
        script += r"""read -rs -p "Пароль из КИМ: " secret
echo
[[ "$secret" =~ ^[[:alnum:]@._!+-]{1,16}$ ]] || { echo "Проверьте пароль"; exit 1; }
"""
    required = {key for (role,num),keys in FIELDS.items() if role==r and num<=n for key in keys}
    if args.apply and not required.issubset(known):
        fail("Не хватает адресов из предыдущих пунктов. Сначала выполни их на этой ВМ.")
    if interactive and not args.apply and not required.issubset(known):
        print("Для пропущенных пунктов в примере взяты IP из КИМ.")
    addr = known if args.apply else {**DEFAULTS,**known}
    script += build(r,n,p,args.mac,args.zone,addr,port)
    if not args.apply:
        print(script)
        return
    if sys.platform != "linux" or os.geteuid() != 0:
        fail("Применение только на Ubuntu с sudo")
    if not re.search(r'^ID="?ubuntu"?$',Path("/etc/os-release").read_text(),re.M):
        fail("Требуется Ubuntu с Netplan и systemd")
    if not Path("/run/systemd/system").is_dir() or not sys.stdin.isatty() or os.getenv("SSH_CONNECTION") or os.getenv("SSH_TTY"):
        fail("Запускайте из локальной консоли VMware")
    status = clone_status(Path("/"))
    if status=="reboot":
        fail("Сначала выполни sudo reboot после пункта 0.")
    if status=="copy":
        fail("Это копия отмеченной ВМ. Сначала выполни пункт 0.")
    if n == 11 and not Path("/usr/share/zoneinfo",args.zone).is_file():
        fail("Часовой пояс отсутствует")
    for dev in p:
        if not Path("/sys/class/net",dev,"device").exists():
            fail("Нет физического адаптера ВМ: "+dev)
    if n != 1 and not state:
        fail("Сначала выполните пункт 1")
    last = state.get("step",0)
    expected = [k for k in STEPS if r in STEPS[k] and k < n]
    if last < max(expected,default=0):
        fail("Сначала выполните предыдущие пункты на этой машине: "+str(expected))
    if last > n:
        fail("Возврат к более раннему пункту может стереть настройки. Восстановите снимок.")
    if state and p and p != state["ports"]:
        fail("Порядок интерфейсов отличается от исходного: "+" ".join(state["ports"]))
    subprocess.run(["ip","-br","link"],check=True)
    print("Пункт",n,r,dict(zip(PORTS[r].split(),p)))
    if "netplan apply" in script:
        print("ВНИМАНИЕ: заменяются все YAML в /etc/netplan. Проверьте снимок VMware.")
    if input("Для применения введите имя роли "+r+": ").strip().lower() != r:
        fail("Отменено")
    result = subprocess.run(["/bin/bash","-c",script])
    if result.returncode:
        fail("Ошибка. Проверьте вывод и копию в /root/kim-*. Не переходите дальше.")
    write_state(r,n,p or state["ports"],known,port,args.mac or state.get("mac"),
                args.zone or state.get("zone"))
    print("Пункт выполнен на этой ВМ. Проверь результат по README.")
    if n==4 and r==C:
        print("Запиши MAC интерфейса v200 для пункта 9 на HQ-RTR.")
    if n==5:
        print(f"Проверка с другой ВМ: ssh -p {port} sshuser@{known[r].ip}")
    later = [k for k in STEPS if k>n and r in STEPS[k]]
    if later:
        print("Следующий пункт для этой ВМ:",later[0],TITLES[later[0]])
        print("Сначала заверши предыдущие пункты на остальных ВМ.")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt,EOFError):
        fail("\nВвод прерван.")
    except (ValueError,KeyError,OSError,subprocess.CalledProcessError) as exc:
        fail(f"Проверь данные и настройки ВМ: {exc}")

