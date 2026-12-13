# Reuse and release audit

The source template is
[`Tuxbull-Open-Source/ansible.template`](https://github.com/Tuxbull-Open-Source/ansible.template)
revision `479eda20a4317ca930de3b04b7d6c0fd87008951`. `tasks/main.yml` SHA-256 is
`15be66db3da9d94d91278d3fa9096310df0b0089acb37409042ac58f7fc326b2` and
`tasks/include-file.yml` SHA-256 is
`37c6a2445cc7b3d164b6c848b9d7b249b01387a41711c21377cf60acedc143f4`.

The installer/configuration boundary is `community.zabbix` 4.3.0, Galaxy artifact
`community-zabbix-4.3.0.tar.gz`, SHA-256
`d30bbf022bc32bae89771f8d3611b31d9a524f5d384ff600067e7d0ba9480a5a`, tag
commit `3d6c7738b2bea9f575982f540e1907c4fe732dd2`. Its released RedHat vars prove
`zabbix-agent2-8.0.<release>` package composition; its template consumes
ListenIP, Server, ServerActive, TLSAccept, TLSConnect, TLSPSKFile and
TLSPSKIdentity. Its PSK task writes the supplied secret as user `zabbix`, mode
0400. The wrapper invokes it under `include_role.apply` with `no_log` and
`diff: false`, and disables its unrelated legacy API path.

The released EL10 path incorrectly requests nonexistent `selinux-policy-epel`.
The narrow local adapter reuses `community.zabbix.zabbix_repo`, then resolves,
installs, and verifies the proven replacements:

- `selinux-policy-targeted-extra-42.1.27-2.el10_3.2` from Rocky CRB, key `6fedfc85`
- `zabbix-selinux-policy-2:8.0.0-release1.el10` from official Zabbix, key `b5333005`

It temporarily masks only the SELinux fact seen by the upstream role and restores
the complete original fact in `always`; kernel enforcing mode is checked before
and after. Remove this adapter when the pinned upstream defect is fixed.

On Rocky Linux 9 x86_64, upstream 4.3.0 does not request EPEL because that
condition begins at EL10. The wrapper uses the official
`https://repo.zabbix.com/zabbix/8.0/stable/rocky/9/$basearch/` path. It validates
the repository-provided key file at SHA-256
`501e584b5c868c3230538197ada3e1204cd7c91e899cc8af2db5ef6445399fc1` and
imports primary fingerprint `4C3D6F2CC75F5146754FC374D913219AB5333005` before package work. It then
downloads these two exact HTTPS artifacts with built-in `get_url` and audits
their checksums, `rpmkeys --checksig`/`rpm -Kv` results, EVRs, and RSA header key:

- `zabbix-agent2` EVR `2:8.0.0-release1.el9`, key `b5333005`, SHA-256 `c94c084f25ca668ea024289b85c4167ef34bdc380869ef90606ae104055ac109`
- `zabbix-selinux-policy` EVR `2:8.0.0-release1.el9`, key `b5333005`, SHA-256 `42eb77ca43c6183991e65a98c424c34aeb95824f7ff21c24f038054b1a46c1b7`

The wrapper installs both checksum-verified downloaded paths in one local DNF
transaction. Dependency resolution disables every repository except approved
Rocky BaseOS, AppStream, and official Zabbix. Local-file DNF GPG checking is
disabled only after the pinned digest, imported full fingerprint, `rpmkeys`,
`rpm -Kv`, exact EVR, and RSA-header-key checks have passed. Installed EVRs and
RSA header keys are checked before the staging directory is removed and before
the upstream role runs, so upstream only configures/services the already exact
Agent2 package. These checks authenticate the RPM payload signatures; they do
not claim detached repository-metadata signing. The wrapper invokes the
upstream Agent2 role without masking SELinux facts,
preserving the normal EL9
`python3-libsemanage`, `python3-policycoreutils`, policy, and boolean path. EL9
does not require the separate EL10 `selinux-policy-targeted-extra` adapter.

Custom built-in `uri` calls are required because the controller cannot reach the
management-only frontend and upstream agent API tasks use a different transport.
Every secret-bearing request delegates over SSH to the configured Zabbix server,
calls loopback with `use_proxy: false`, and uses `no_log`/`diff: false`. Zabbix 8
bearer authentication, exact object resolution, ownership tagging, unowned-host
refusal, explicit update fields, and exact readback are local security policy.

`requirements.yml` pins the complete dependency closure used by
`community.zabbix` 4.3.0. Checksums are verified by
`scripts/verify_collection_artifacts.py`; the remaining known hashes are encoded
there and downloaded only to caller-provided scratch storage.
