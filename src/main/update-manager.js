const { Notification, dialog, shell, app } = require('electron');
const https = require('https');
const fs = require('fs');
const path = require('path');
const AdmZip = require('adm-zip');

function compareSemver(a, b) {
  const pa = (a || '').replace(/^v/, '').split('.').map(Number);
  const pb = (b || '').replace(/^v/, '').split('.').map(Number);
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    const na = pa[i] || 0;
    const nb = pb[i] || 0;
    if (na > nb) return 1;
    if (na < nb) return -1;
  }
  return 0;
}

class UpdateManager {
  constructor(options = {}) {
    this.appName = options.appName || 'GoingHub';
    this.appRepo = options.appRepo || 'scott20201225/GoingHub';
    this.kernelRepo = options.kernelRepo || 'niyouqianma/workbuddy2api-hub';
    this.backendManager = options.backendManager;
    this.trayManager = options.trayManager;
    this.windowManager = options.windowManager;
    this.isChecking = false;
    this.isUpdating = false;
  }

  getCurrentVersion() {
    if (!this.backendManager) return 'v2.1.1';
    const versionFile = path.join(this.backendManager.activeCoreDir, 'version.json');
    if (fs.existsSync(versionFile)) {
      try {
        const data = JSON.parse(fs.readFileSync(versionFile, 'utf8'));
        return data.version || 'v2.1.1';
      } catch (e) {
        // ignore
      }
    }
    return 'v2.1.1';
  }

  setCurrentVersion(versionInfo) {
    if (!this.backendManager) return;
    const versionFile = path.join(this.backendManager.activeCoreDir, 'version.json');
    try {
      fs.writeFileSync(versionFile, JSON.stringify(versionInfo, null, 2), 'utf8');
    } catch (e) {
      console.error('[UpdateManager] Failed to write version.json:', e);
    }
  }

  /**
   * Follows HTTP 301/302 redirects to find latest release tag without API rate-limit.
   */
  async checkLatestTag(repo) {
    const url = `https://github.com/${repo}/releases/latest`;
    return new Promise((resolve) => {
      https.get(url, {
        headers: { 'User-Agent': `Mozilla/5.0 (${this.appName}-Updater)` }
      }, (res) => {
        if (res.statusCode >= 300 && res.statusCode < 400 && res.headers.location) {
          const match = res.headers.location.match(/\/releases\/tag\/([^/?#]+)/);
          if (match && match[1]) {
            return resolve(match[1]);
          }
        }
        if (res.statusCode === 200) {
          return resolve(null);
        }
        resolve(null);
      }).on('error', (err) => {
        console.error(`[UpdateManager] Check tag error for ${repo}:`, err);
        resolve(null);
      });
    });
  }

  /**
   * Download a binary buffer following redirects.
   */
  downloadBuffer(url, maxRedirects = 6) {
    return new Promise((resolve, reject) => {
      if (maxRedirects < 0) return reject(new Error('下载跳转过多 (Too many redirects)'));

      https.get(url, {
        headers: { 'User-Agent': `${this.appName}-HotUpdater` }
      }, (res) => {
        if (res.statusCode >= 300 && res.statusCode < 400 && res.headers.location) {
          return resolve(this.downloadBuffer(res.headers.location, maxRedirects - 1));
        }
        if (res.statusCode !== 200) {
          return reject(new Error(`下载失败，服务器返回 HTTP ${res.statusCode}`));
        }
        const chunks = [];
        res.on('data', chunk => chunks.push(chunk));
        res.on('end', () => resolve(Buffer.concat(chunks)));
      }).on('error', reject);
    });
  }

  copyDirRecursive(src, dest) {
    fs.mkdirSync(dest, { recursive: true });
    const entries = fs.readdirSync(src, { withFileTypes: true });
    for (const entry of entries) {
      const srcPath = path.join(src, entry.name);
      const destPath = path.join(dest, entry.name);
      if (entry.isDirectory()) {
        if (entry.name !== '__pycache__' && entry.name !== '.git') {
          this.copyDirRecursive(srcPath, destPath);
        }
      } else if (entry.isFile()) {
        fs.copyFileSync(srcPath, destPath);
      }
    }
  }

  /**
   * Cross-platform safe directory swap with retry (handles Windows file locks & EBUSY).
   */
  async safeSwapCoreDirs(stagingContentDir, targetCoreDir, backupDir) {
    fs.rmSync(backupDir, { recursive: true, force: true });

    if (fs.existsSync(targetCoreDir)) {
      let backedUp = false;
      for (let attempt = 0; attempt < 5; attempt++) {
        try {
          fs.renameSync(targetCoreDir, backupDir);
          backedUp = true;
          break;
        } catch (e) {
          await new Promise(r => setTimeout(r, 200 * (attempt + 1)));
        }
      }
      if (!backedUp) {
        this.copyDirRecursive(targetCoreDir, backupDir);
        fs.rmSync(targetCoreDir, { recursive: true, force: true });
      }
    }

    let moved = false;
    for (let attempt = 0; attempt < 5; attempt++) {
      try {
        if (fs.existsSync(targetCoreDir)) {
          fs.rmSync(targetCoreDir, { recursive: true, force: true });
        }
        fs.renameSync(stagingContentDir, targetCoreDir);
        moved = true;
        break;
      } catch (e) {
        await new Promise(r => setTimeout(r, 200 * (attempt + 1)));
      }
    }
    if (!moved) {
      this.copyDirRecursive(stagingContentDir, targetCoreDir);
      fs.rmSync(stagingContentDir, { recursive: true, force: true });
    }
  }

  /**
   * Check for updates (Dual-channel: app installer first, then kernel hot update).
   */
  async checkForUpdates(options = { manual: true }) {
    if (this.isChecking || this.isUpdating) {
      if (options.manual) {
        new Notification({
          title: this.appName,
          body: '正在进行更新检查或下载中，请稍候...'
        }).show();
      }
      return;
    }

    this.isChecking = true;
    const currentAppVersion = app.getVersion();
    const currentKernelVersion = this.getCurrentVersion();

    if (options.manual) {
      new Notification({
        title: this.appName,
        body: `正在连接官方仓库检查最新版本（客户端: v${currentAppVersion}，内核: ${currentKernelVersion}）...`
      }).show();
    }

    try {
      // 1. 优先检查客户端主程序（安装包）更新
      const latestAppTag = await this.checkLatestTag(this.appRepo);
      const hasAppUpdate = latestAppTag && (compareSemver(latestAppTag, currentAppVersion) > 0);

      if (hasAppUpdate) {
        this.isChecking = false;
        const res = await dialog.showMessageBox({
          type: 'info',
          title: `${this.appName} 发现新版本安装包`,
          message: `发现 ${this.appName} 客户端新版本：${latestAppTag}`,
          detail: `• 当前本地客户端：v${currentAppVersion}\n• 官方最新安装包：${latestAppTag}\n\n检测到官方发布了新的完整客户端安装包（包含最新核心引擎架构、功能增强与修复）。建议立即升级安装包以获得完整支持。\n\n点击“前往下载”可直接访问发布页面获取最新安装包。`,
          buttons: ['前往下载安装包', '稍后再说'],
          defaultId: 0,
          cancelId: 1
        });

        if (res.response === 0) {
          shell.openExternal(`https://github.com/${this.appRepo}/releases/tag/${latestAppTag}`);
        }
        return;
      }

      // 2. 客户端为最新时，检测后端网关内核是否有轻量热补丁
      const latestKernelTag = await this.checkLatestTag(this.kernelRepo);
      this.isChecking = false;

      const hasKernelUpdate = latestKernelTag && (compareSemver(latestKernelTag, currentKernelVersion) > 0);

      if (hasKernelUpdate) {
        const res = await dialog.showMessageBox({
          type: 'question',
          title: `${this.appName} 发现内核热补丁`,
          message: `发现网关核心新补丁：${latestKernelTag}`,
          detail: `• 当前本地内核：${currentKernelVersion}\n• 官方最新内核：${latestKernelTag}\n\n热更新将自动拉取官方最新核心代码并毫秒级重启，不影响已保存的账号凭证。\n\n是否立即进行内核热更新？`,
          buttons: ['立即热更新', '稍后提醒'],
          defaultId: 0,
          cancelId: 1
        });

        if (res.response === 0) {
          await this.applyKernelUpdate(latestKernelTag);
        }
        return;
      }

      // 3. 两者都已是最新版本
      if (options.manual) {
        await dialog.showMessageBox({
          type: 'info',
          title: `${this.appName} 检查更新`,
          message: '当前已是最新版本',
          detail: `• 客户端版本：v${currentAppVersion}（最新）\n• 网关内核版本：${currentKernelVersion}（最新）\n\n所有组件均与官方保持同步，无需更新。`,
          buttons: ['好的']
        });
      }
    } catch (e) {
      this.isChecking = false;
      console.error('[UpdateManager] Check failed:', e);
      if (options.manual) {
        new Notification({
          title: this.appName,
          body: `检查更新异常：${e.message}`
        }).show();
      }
    }
  }

  /**
   * Apply kernel hot update.
   */
  async applyKernelUpdate(targetTag) {
    if (this.isUpdating) return;
    this.isUpdating = true;

    new Notification({
      title: `${this.appName} 热更新`,
      body: `正在下载 ${targetTag} 官方代码包并自动部署...`
    }).show();

    try {
      const zipUrl = `https://github.com/${this.kernelRepo}/archive/refs/tags/${targetTag}.zip`;
      console.log(`[UpdateManager] Downloading zip from ${zipUrl}...`);
      const zipBuffer = await this.downloadBuffer(zipUrl);

      const stagingDir = path.join(this.backendManager.userData, 'core_staging');
      const backupDir = path.join(this.backendManager.userData, 'core_backup');
      const coreDir = this.backendManager.activeCoreDir;

      fs.rmSync(stagingDir, { recursive: true, force: true });
      fs.mkdirSync(stagingDir, { recursive: true });

      const zip = new AdmZip(zipBuffer);
      zip.extractAllTo(stagingDir, true);

      const subEntries = fs.readdirSync(stagingDir);
      let contentDir = stagingDir;
      for (const e of subEntries) {
        const full = path.join(stagingDir, e);
        if (fs.statSync(full).isDirectory() && fs.existsSync(path.join(full, 'wb_proxy.py'))) {
          contentDir = full;
          break;
        }
      }

      if (!fs.existsSync(path.join(contentDir, 'wb_proxy.py'))) {
        throw new Error('下载的代码包完整性校验未通过（缺少核心脚本 wb_proxy.py）');
      }

      console.log('[UpdateManager] Package verified. Applying cross-platform atomic swap...');

      await this.backendManager.stop();
      await this.safeSwapCoreDirs(contentDir, coreDir, backupDir);
      fs.rmSync(stagingDir, { recursive: true, force: true });

      this.setCurrentVersion({
        version: targetTag,
        updatedAt: new Date().toISOString(),
        source: this.kernelRepo
      });

      console.log('[UpdateManager] Restarting backend with new core...');
      await this.backendManager.start();
      await this.backendManager.waitForReady(15000);

      if (this.trayManager) {
        this.trayManager.updateMenu(true);
      }

      await dialog.showMessageBox({
        type: 'info',
        title: `${this.appName} 热更新成功`,
        message: '🎉 网关内核已成功升级！',
        detail: `核心引擎已无缝升级至官方最新版 ${targetTag}，所有本地服务已恢复运行。`,
        buttons: ['确定']
      });
    } catch (err) {
      console.error('[UpdateManager] Hot update failed:', err);

      const coreDir = this.backendManager.activeCoreDir;
      const backupDir = path.join(this.backendManager.userData, 'core_backup');
      if (!fs.existsSync(path.join(coreDir, 'wb_proxy.py')) && fs.existsSync(backupDir)) {
        try {
          fs.rmSync(coreDir, { recursive: true, force: true });
          fs.renameSync(backupDir, coreDir);
          await this.backendManager.start();
        } catch (re) {
          console.error('[UpdateManager] Recovery failed:', re);
        }
      }

      await dialog.showMessageBox({
        type: 'error',
        title: `${this.appName} 热更新失败`,
        message: '内核热更新中断',
        detail: `错误详情: ${err.message}\n已安全保持当前版本运行，未影响现有配置。`,
        buttons: ['确定']
      });
    } finally {
      this.isUpdating = false;
    }
  }
}

module.exports = UpdateManager;
