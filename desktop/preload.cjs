const { contextBridge, ipcRenderer } = require('electron')

const updater = {
  getState: () => ipcRenderer.invoke('desktop-updater:get-state'),
  check: () => ipcRenderer.invoke('desktop-updater:check'),
  download: () => ipcRenderer.invoke('desktop-updater:download'),
  install: () => ipcRenderer.invoke('desktop-updater:install'),
  openRelease: () => ipcRenderer.invoke('desktop-updater:open-release'),
  onState: (callback) => {
    const listener = (_event, state) => callback(state)
    ipcRenderer.on('desktop-updater:state', listener)
    return () => ipcRenderer.removeListener('desktop-updater:state', listener)
  },
}

const desktopInput = {
  setRemoteInputCapture: (active) =>
    ipcRenderer.invoke('desktop-input:set-remote-capture', Boolean(active)),
}

contextBridge.exposeInMainWorld('accopsDesktop', { updater, desktopInput })
