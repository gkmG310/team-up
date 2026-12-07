'use strict';

// This entry point runs only as the protected Node verifier launcher.
// The worker uses the same Vite config merge without the AppContainer pipe adapter.
const cp = require('node:child_process');
const { randomUUID } = require('node:crypto');
const { once } = require('node:events');
const fs = require('node:fs');
const { createRequire, syncBuiltinESMExports } = require('node:module');
const net = require('node:net');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

const rollupReport = "const r=require('node:process').report;r.excludeNetwork=true;console.log(JSON.stringify(r.getReport().header));";

function within(root, target) {
    const relative = path.relative(root, target);
    return relative !== '' && relative !== '..' && !relative.startsWith('..' + path.sep) && !path.isAbsolute(relative);
}

async function localPipe() {
    const name = '\\\\.\\pipe\\LOCAL\\TeamUpVerify-' + randomUUID();
    const server = net.createServer();
    server.listen(name);
    await once(server, 'listening');
    const connected = once(server, 'connection');
    let fd;
    try {
        fd = fs.openSync(name, 'r+');
        const [peer] = await connected;
        return {
            fd,
            peer,
            closeDescriptor() {
                if (fd !== undefined) {
                    const open = fd;
                    fd = undefined;
                    fs.closeSync(open);
                }
            },
        };
    } catch (error) {
        if (fd !== undefined) fs.closeSync(fd);
        throw error;
    } finally {
        server.close();
    }
}

function runRollupReport(spawnSync, file, args, temp) {
    const scratch = fs.mkdtempSync(path.join(temp, 'rollup-report-'));
    const stdout = path.join(scratch, 'stdout');
    const stderr = path.join(scratch, 'stderr');
    let output;
    let errors;
    try {
        output = fs.openSync(stdout, 'wx');
        errors = fs.openSync(stderr, 'wx');
        const result = spawnSync(file, args, {
            cwd: scratch, windowsHide: true, timeout: 3000, stdio: ['ignore', output, errors],
        });
        return { ...result, stdout: fs.readFileSync(stdout, 'utf8'), stderr: fs.readFileSync(stderr, 'utf8') };
    } finally {
        if (output !== undefined) fs.closeSync(output);
        if (errors !== undefined) fs.closeSync(errors);
        fs.rmSync(scratch, { recursive: true });
    }
}

async function installLocalStdio(viteDirectory, temp) {
    const requireVite = createRequire(path.join(viteDirectory, 'package.json'));
    const esbuildPackage = requireVite.resolve('esbuild/package.json');
    const requireEsbuild = createRequire(esbuildPackage);
    const packageName = '@esbuild/win32-' + process.arch;
    const expected = requireEsbuild.resolve(packageName + '/esbuild.exe');
    const packageVersion = requireVite(esbuildPackage).version;
    const deps = path.resolve(viteDirectory, '..');
    if (!within(deps, esbuildPackage) || !within(deps, expected)
        || !fs.lstatSync(expected).isFile() || !/^\d+\.\d+\.\d+$/.test(packageVersion)) {
        throw new Error('Native esbuild is outside the verified Vite dependency tree');
    }

    const spawn = cp.spawn;
    const spawnSync = cp.spawnSync;
    const input = await localPipe();
    let output;
    try {
        output = await localPipe();
    } catch (error) {
        input.closeDescriptor();
        input.peer.destroy();
        throw error;
    }

    let used = false;
    cp.spawn = function (file, args, options) {
        if (typeof file !== 'string' || path.resolve(file) !== expected
            || !Array.isArray(args) || !args[0]?.startsWith('--service=')) {
            return Reflect.apply(spawn, this, arguments);
        }
        if (args.length !== 2 || args[0] !== '--service=' + packageVersion || args[1] !== '--ping'
            || !Array.isArray(options?.stdio) || options.stdio.join(',') !== 'pipe,pipe,inherit'
            || options.cwd !== process.cwd()) {
            throw new Error('Unsupported native esbuild service launch');
        }
        if (used) throw new Error('Vite requested a second native esbuild service');
        used = true;
        try {
            const child = spawn(file, args, {
                cwd: process.cwd(), windowsHide: true, stdio: [input.fd, output.fd, 'inherit'],
            });
            child.stdin = child.stdio[0] = input.peer;
            child.stdout = child.stdio[1] = output.peer;
            return child;
        } finally {
            input.closeDescriptor();
            output.closeDescriptor();
        }
    };
    cp.spawnSync = function (file, args, options) {
        if (file === process.execPath && Array.isArray(args) && args[0] === '-p' && args[1] === rollupReport) {
            if (args.length !== 2 || options?.encoding !== 'utf8' || options.timeout !== 3000
                || options.windowsHide !== true || options.stdio !== undefined) {
                throw new Error('Unsupported Rollup diagnostic launch');
            }
            return runRollupReport(spawnSync, file, args, temp);
        }
        return Reflect.apply(spawnSync, this, arguments);
    };
    syncBuiltinESMExports();
    return () => {
        cp.spawn = spawn;
        cp.spawnSync = spawnSync;
        syncBuiltinESMExports();
        if (used) requireVite('esbuild').stop();
        input.closeDescriptor();
        output.closeDescriptor();
        input.peer.destroy();
        output.peer.destroy();
    };
}

async function main() {
    const plan = JSON.parse(process.argv[2]);
    const entry = path.resolve(plan.entry);
    const viteDirectory = path.resolve(path.dirname(entry), '..');
    const project = path.resolve(plan.project);
    const temp = path.resolve(plan.outDir);
    if (path.basename(entry) !== 'vite.js' || !within(project, entry)
        || !path.isAbsolute(plan.outDir) || temp !== path.resolve(process.env.TEMP)) {
        throw new Error('Unverified Vite entry or temporary directory');
    }
    process.chdir(project);

    // Keep any project configuration and plugins. Only supply the options
    // needed for sealed verification, through the same builder as Vite CLI.
    delete process.env.ESBUILD_BINARY_PATH;
    const restore = plan.isolated && process.platform === 'win32'
        ? await installLocalStdio(viteDirectory, temp) : undefined;
    try {
        const { createBuilder } = await import(pathToFileURL(path.join(viteDirectory, 'dist', 'node', 'index.js')).href);
        const builder = await createBuilder({
            configFile: plan.configFile ?? undefined,
            configLoader: 'native',
            mode: plan.mode ?? undefined,
            base: plan.base ?? undefined,
            resolve: { preserveSymlinks: true },
            build: { outDir: temp, emptyOutDir: false, watch: null },
        }, null);
        const builds = [builder.config, ...Object.values(builder.environments).map(environment => environment.config)];
        for (const config of builds) {
            const build = config.build;
            const outputs = [build.rollupOptions?.output].flat();
            if (path.resolve(build.outDir) !== temp || build.emptyOutDir !== false || build.watch
                || build.write !== true || config.resolve.preserveSymlinks !== true
                || outputs.some(output => output?.file != null || output?.dir != null)) {
                throw new Error('Project configuration changed the isolated verification build options');
            }
        }
        await builder.buildApp();
    } finally {
        restore?.();
    }
}

main().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
