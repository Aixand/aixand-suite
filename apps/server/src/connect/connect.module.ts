import { Controller, Get, Header, Module, ServiceUnavailableException, StreamableFile } from '@nestjs/common';
import { constants } from 'node:fs';
import { lstat, open } from 'node:fs/promises';
import { dirname, isAbsolute, resolve } from 'node:path';

const managedLimit = 128 * 1024 * 1024;
const linux = { filename: 'aixand-connect-managed-linux-x86_64.tar.gz', variable: 'AIXAND_CONNECT_MANAGED_LINUX_X64' };
const macos = { filename: 'aixand-connect-managed-macos-arm64.tar.gz', variable: 'AIXAND_CONNECT_MANAGED_MACOS_ARM64' };
const windows = { filename: 'aixand-connect-managed-windows-x86_64.zip', variable: 'AIXAND_CONNECT_MANAGED_WINDOWS_X64' };

function managedPath(artifact: { filename: string; variable: string }) {
  const companion = process.env.AIXAND_CONNECT_COMPANION;
  return process.env[artifact.variable] ||
    resolve(companion && isAbsolute(companion) ? dirname(companion) : '../../build/connect', artifact.filename);
}

function validFile(info: Awaited<ReturnType<typeof lstat>> | null, limit: number) {
  return Boolean(info?.isFile() && info.size > 0 && info.size <= limit);
}

async function managedAvailable(file: string) {
  const info = isAbsolute(file) ? await lstat(file).catch(() => null) : null;
  return validFile(info, managedLimit);
}

async function hasInstaller(file: string, filename: string) {
  if (file !== resolve(dirname(file), filename)) return false;
  const marker = resolve(dirname(file), 'managed-installers.json');
  if (!validFile(await lstat(marker).catch(() => null), 1024)) return false;
  const handle = await open(marker, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0) | (constants.O_NONBLOCK ?? 0)).catch(() => null);
  if (!handle) return false;
  try {
    if (!validFile(await handle.stat(), 1024)) return false;
    const buffer = Buffer.alloc(1025);
    const { bytesRead } = await handle.read(buffer, 0, buffer.length, 0);
    if (bytesRead === buffer.length) return false;
    const list: unknown = JSON.parse(buffer.subarray(0, bytesRead).toString('utf8'));
    return Array.isArray(list) && list.includes(filename);
  } catch {
    return false;
  } finally {
    await handle.close();
  }
}

@Controller('connect')
export class ConnectController {
  @Get('companion')
  @Header('Cache-Control', 'private, no-store')
  async companion() {
    const file = process.env.AIXAND_CONNECT_COMPANION ?? resolve('../../build/connect/companion.pyz');
    if (!isAbsolute(file)) throw new ServiceUnavailableException('The Connect companion path must be absolute.');
    return this.download(file, 'aixand-connect.pyz', 'application/zip', 16 * 1024 * 1024);
  }

  @Get('companion/managed')
  @Header('Cache-Control', 'private, no-store')
  async managedAvailability() {
    const entries = [linux, macos, windows];
    const [available, macosArm64, windowsX64] = await Promise.all(entries.map(artifact => managedAvailable(managedPath(artifact))));
    const checks = await Promise.all(entries.map((artifact, index) =>
      [available, macosArm64, windowsX64][index] && hasInstaller(managedPath(artifact), artifact.filename)));
    const installers = ['linux-x86_64', 'macos-arm64', 'windows-x86_64'].filter((_target, index) => checks[index]);
    return { available, macosArm64, windowsX64, ...(installers.length ? { installers } : {}) };
  }

  @Get('companion/managed/linux-x86_64')
  @Header('Cache-Control', 'private, no-store')
  @Header('X-Content-Type-Options', 'nosniff')
  async managedLinux() {
    return this.download(managedPath(linux), linux.filename, 'application/gzip', managedLimit);
  }

  @Get('companion/managed/macos-arm64')
  @Header('Cache-Control', 'private, no-store')
  @Header('X-Content-Type-Options', 'nosniff')
  async managedMacos() {
    return this.download(managedPath(macos), macos.filename, 'application/gzip', managedLimit);
  }

  @Get('companion/managed/windows-x86_64')
  @Header('Cache-Control', 'private, no-store')
  @Header('X-Content-Type-Options', 'nosniff')
  async managedWindows() {
    return this.download(managedPath(windows), windows.filename, 'application/zip', managedLimit);
  }

  private async download(file: string, name: string, type: string, limit: number) {
    if (!isAbsolute(file)) throw new ServiceUnavailableException('The Connect companion path must be absolute.');
    const error = new ServiceUnavailableException('The Connect companion is unavailable. Build or install the Connect component.');
    if (!validFile(await lstat(file).catch(() => null), limit)) throw error;
    const handle = await open(file, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0) | (constants.O_NONBLOCK ?? 0))
      .catch(() => null);
    if (!handle) throw error;
    try {
      const info = await handle.stat();
      if (!validFile(info, limit)) throw error;
      return new StreamableFile(handle.createReadStream(), {
        type, disposition: `attachment; filename="${name}"`, length: info.size,
      });
    } catch {
      await handle.close();
      throw error;
    }
  }
}

@Module({ controllers: [ConnectController] })
export class ConnectModule {}
