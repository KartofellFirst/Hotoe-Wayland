import QtQuick
import QtQuick.Window
import QtWebEngine
import QtWebChannel
import org.kde.layershell as LayerShell

Window {
    id: root
    width: Screen.width
    height: Screen.height
    color: "transparent"
    visible: true

    LayerShell.Window.scope: "waydland-island"
    LayerShell.Window.layer: LayerShell.Window.LayerOverlay
    LayerShell.Window.anchors: LayerShell.Window.AnchorTop | LayerShell.Window.AnchorBottom | LayerShell.Window.AnchorLeft | LayerShell.Window.AnchorRight
    LayerShell.Window.exclusionZone: -1
    LayerShell.Window.keyboardInteractivity: LayerShell.Window.KeyboardInteractivityOnDemand

    WebChannel {
        id: channel
        Component.onCompleted: channel.registerObject("bridge", bridge)
    }

    WebEngineProfile {
        id: appProfile
        storageName: appId
        offTheRecord: false
    }

    WebEngineView {
        id: view
        anchors.fill: parent
        profile: appProfile
        backgroundColor: "transparent"
        webChannel: channel
        settings.localContentCanAccessRemoteUrls: true

        Component.onCompleted: {
            userScripts.collection = [{
                name: "hotoe-shim",
                sourceCode: shimSource,
                injectionPoint: WebEngineScript.DocumentCreation,
                worldId: WebEngineScript.MainWorld
            }]
            url = pageUrl
            forceActiveFocus()
        }

        onNavigationRequested: request => {
            if (request.isMainFrame && request.url.toString() !== pageUrl.toString()) {
                console.warn("[blocked navigation]", request.url, "- use iframe or openExternal()")
                request.reject()
            }
        }

        onLoadingChanged: info => {
            if (info.status === WebEngineView.LoadSucceededStatus)
                bridge.pageLoaded()
        }

        HoverHandler {
            onPointChanged: if (hovered) bridge.pointer(point.position.x, point.position.y)
            onHoveredChanged: {
                root.LayerShell.Window.keyboardInteractivity = hovered
                    ? LayerShell.Window.KeyboardInteractivityOnDemand
                    : LayerShell.Window.KeyboardInteractivityNone
                if (hovered)
                    view.forceActiveFocus()
                bridge.hover(hovered)
                root.update()
            }
        }
    }

    Connections {
        target: bridge
        function onScript(code) { view.runJavaScript(code) }
    }
}
