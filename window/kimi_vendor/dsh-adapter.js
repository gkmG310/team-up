// DSH 已输出公开投影；窗口只做展示，不再二次投影。
window.SANYUAN_PUBLIC_PROJECTION = { projectPublicSnapshot: function (raw) { document.documentElement.dataset.dshProjector = 'identity'; return raw; } };

