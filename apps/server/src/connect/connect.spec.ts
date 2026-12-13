import { afterEach, describe, expect, it } from 'vitest';
import { mkdtemp, rm, truncate, writeFile, symlink } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { ConnectController } from './connect.module.js';

const directories: string[] = [];
const saved = process.env.AIXAND_CONNECT_COMPANION;
const managedKey = 'AIXAND_CONNECT_MANAGED_LINUX_X64';
const managedMacosKey = 'AIXAND_CONNECT_MANAGED_MACOS_ARM64';
const managedWindowsKey = 'AIXAND_CONNECT_MANAGED_WINDOWS_X64';
const savedManaged = process.env[managedKey];
const savedManagedMacos = process.env[managedMacosKey];
const savedManagedWindows = process.env[managedWindowsKey];
afterEach(async () => {
  if (saved === undefined) delete process.env.AIXAND_CONNECT_COMPANION;
  else process.env.AIXAND_CONNECT_COMPANION = saved;
  if (savedManaged === undefined) delete process.env[managedKey];
  else process.env[managedKey] = savedManaged;
  if (savedManagedMacos === undefined) delete process.env[managedMacosKey];
  else process.env[managedMacosKey] = savedManagedMacos;
  if (savedManagedWindows === undefined) delete process.env[managedWindowsKey];
  else process.env[managedWindowsKey] = savedManagedWindows;
  await Promise.all(directories.splice(0).map(path => rm(path, { recursive: true, force: true })));
});
describe('Connect component download', () => {
  it('streams the selected component bytes without executing or rebuilding them', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'suite-connect-download-')); directories.push(directory);
    const file = join(directory, 'companion.pyz'), bytes = Buffer.from('PK synthetic companion fixture');
    await writeFile(file, bytes); process.env.AIXAND_CONNECT_COMPANION = file;
    const response = await new ConnectController().companion();
    const chunks: Buffer[] = [];
    for await (const chunk of response.getStream()) chunks.push(Buffer.from(chunk));
    expect(Buffer.concat(chunks)).toEqual(bytes);
    expect(response.getHeaders()).toMatchObject({ type: 'application/zip', length: bytes.length });
  });
  it('refuses missing, relative or redirected component files', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'suite-connect-unavailable-')); directories.push(directory);
    const controller = new ConnectController();
    process.env.AIXAND_CONNECT_COMPANION = 'relative/companion.pyz';
    await expect(controller.companion()).rejects.toThrow('absolute');
    process.env.AIXAND_CONNECT_COMPANION = join(directory, 'absent');
    await expect(controller.companion()).rejects.toThrow('unavailable');
    const target = join(directory, 'fixture.pyz'); await writeFile(target, 'fixture');
    try { await symlink(target, join(directory, 'redirect.pyz')); } catch { return; }
    process.env.AIXAND_CONNECT_COMPANION = join(directory, 'redirect.pyz');
    await expect(controller.companion()).rejects.toThrow('unavailable');
  });
  it('reports and streams the Linux managed bundle with its own filename and size limit', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'suite-managed-download-')); directories.push(directory);
    const controller = new ConnectController();
    const file = join(directory, 'managed.tar.gz');
    process.env[managedKey] = file;
    process.env[managedMacosKey] = join(directory, 'macos.tar.gz');
    process.env[managedWindowsKey] = join(directory, 'windows.zip');
    expect(await controller.managedAvailability()).toEqual({ available: false, macosArm64: false, windowsX64: false });
    const marker = Buffer.from([0x1f, 0x8b, 8, 0]);
    await writeFile(file, marker);
    const length = 32 * 1024 * 1024;
    await truncate(file, length);
    expect(await controller.managedAvailability()).toEqual({ available: true, macosArm64: false, windowsX64: false });
    const response = await controller.managedLinux();
    expect(response.getHeaders()).toMatchObject({ type: 'application/gzip', length,
      disposition: 'attachment; filename="aixand-connect-managed-linux-x86_64.tar.gz"' });
    let received = 0;
    for await (const chunk of response.getStream()) {
      if (!received) expect(chunk.subarray(0, marker.length)).toEqual(marker);
      received += chunk.length;
    }
    expect(received).toBe(length);
    await truncate(file, 129 * 1024 * 1024);
    expect(await controller.managedAvailability()).toEqual({ available: false, macosArm64: false, windowsX64: false });
    await expect(controller.managedLinux()).rejects.toThrow('unavailable');
    process.env[managedKey] = 'relative/managed.tar.gz';
    expect(await controller.managedAvailability()).toEqual({ available: false, macosArm64: false, windowsX64: false });
    await expect(controller.managedLinux()).rejects.toThrow('absolute');
  });
  it('offers the Windows ZIP independently of the Linux archive', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'suite-managed-windows-')); directories.push(directory);
    process.env[managedKey] = join(directory, 'missing.tar.gz');
    process.env[managedMacosKey] = join(directory, 'missing-mac.tar.gz');
    const file = join(directory, 'managed.zip');
    process.env[managedWindowsKey] = file;
    const bytes = Buffer.from('PK Windows fixture');
    await writeFile(file, bytes);
    const controller = new ConnectController();
    expect(await controller.managedAvailability()).toEqual({ available: false, macosArm64: false, windowsX64: true });
    const download = await controller.managedWindows();
    expect(download.getHeaders()).toMatchObject({ type: 'application/zip',
      disposition: 'attachment; filename="aixand-connect-managed-windows-x86_64.zip"' });
    const chunks: Buffer[] = [];
    for await (const chunk of download.getStream()) chunks.push(Buffer.from(chunk));
    expect(Buffer.concat(chunks)).toEqual(bytes);
  });
  it('finds the macOS bundle beside the configured base companion', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'suite-managed-macos-')); directories.push(directory);
    process.env.AIXAND_CONNECT_COMPANION = join(directory, 'companion.pyz');
    delete process.env[managedMacosKey];
    process.env[managedKey] = join(directory, 'missing-linux.tar.gz');
    process.env[managedWindowsKey] = join(directory, 'missing-windows.zip');
    const filename = 'aixand-connect-managed-macos-arm64.tar.gz';
    const bytes = Buffer.from('macOS bundle fixture');
    await writeFile(join(directory, filename), bytes);
    const controller = new ConnectController();
    expect(await controller.managedAvailability()).toEqual({ available: false, macosArm64: true, windowsX64: false });
    const download = await controller.managedMacos();
    expect(download.getHeaders()).toMatchObject({ type: 'application/gzip',
      disposition: `attachment; filename="${filename}"` });
    const chunks: Buffer[] = [];
    for await (const chunk of download.getStream()) chunks.push(Buffer.from(chunk));
    expect(Buffer.concat(chunks)).toEqual(bytes);
    await writeFile(join(directory, 'managed-installers.json'), JSON.stringify([filename, 'aixand-connect-managed-linux-x86_64.tar.gz']));
    expect(await controller.managedAvailability()).toEqual({
      available: false, macosArm64: true, windowsX64: false, installers: ['macos-arm64'],
    });
  });
});
