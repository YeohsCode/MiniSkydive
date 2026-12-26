// Boot an isolated APFS copy of the Apple-virtualization MacArena disk.
// No host folder, USB passthrough, microphone, or shared clipboard.
import Foundation
import AppKit
import Virtualization

struct Failure: Error { let message: String }

func configure(_ folder: URL) throws -> VZVirtualMachineConfiguration {
    let data = try Data(contentsOf: folder.appendingPathComponent("config.plist"))
    let config = try PropertyListSerialization.propertyList(from: data, format: nil) as! [String: Any]
    let system = config["System"] as! [String: Any]
    let mac = system["MacPlatform"] as! [String: Any]
    guard config["Backend"] as? String == "Apple", system["Architecture"] as? String == "aarch64",
          let hardware = VZMacHardwareModel(dataRepresentation: mac["HardwareModel"] as! Data),
          hardware.isSupported, VZVirtualMachine.isSupported,
          let identity = VZMacMachineIdentifier(dataRepresentation: mac["MachineIdentifier"] as! Data)
    else { throw Failure(message: "MacArena hardware not supported") }
    let vm = VZVirtualMachineConfiguration()
    let platform = VZMacPlatformConfiguration()
    platform.hardwareModel = hardware
    platform.machineIdentifier = identity
    platform.auxiliaryStorage = VZMacAuxiliaryStorage(url: folder.appendingPathComponent("AuxiliaryStorage"))
    vm.platform = platform
    vm.bootLoader = VZMacOSBootLoader()
    vm.cpuCount = 6
    vm.memorySize = UInt64(system["MemorySize"] as! Int) * 1024 * 1024
    let disk = try VZDiskImageStorageDeviceAttachment(url: folder.appendingPathComponent("guest.raw"),readOnly: false)
    vm.storageDevices = [VZVirtioBlockDeviceConfiguration(attachment:disk)]
    let graphics = VZMacGraphicsDeviceConfiguration()
    let display = (config["Display"] as! [[String:Any]])[0]
    #if PRIVATE_DESKTOP
    // Match the video surface exactly. Double downsampling made small text
    // illegible, and made the visual and input grids disagree.
    graphics.displays = [VZMacGraphicsDisplayConfiguration(
        widthInPixels: 1280, heightInPixels: 800, pixelsPerInch: display["PixelsPerInch"] as! Int)]
    #else
    graphics.displays = [VZMacGraphicsDisplayConfiguration(widthInPixels:display["WidthPixels"] as! Int, heightInPixels:display["HeightPixels"] as! Int, pixelsPerInch: display["PixelsPerInch"] as! Int)]
    #endif
    vm.graphicsDevices = [graphics]
    vm.keyboards = [VZMacKeyboardConfiguration()]
    vm.pointingDevices = [VZMacTrackpadConfiguration()]
    vm.entropyDevices = [VZVirtioEntropyDeviceConfiguration()]
    vm.memoryBalloonDevices = [VZVirtioTraditionalMemoryBalloonDeviceConfiguration()]
    let network = VZVirtioNetworkDeviceConfiguration()
    network.attachment = VZNATNetworkDeviceAttachment()
    network.macAddress = VZMACAddress(string: (config["Network"] as! [[String:Any]])[0]["MacAddress"] as! String)!
    vm.networkDevices = [network]
    try vm.validate()
    return vm
}

class Session: NSObject, VZVirtualMachineDelegate {
    func guestDidStop(_ virtualMachine: VZVirtualMachine) { exit(0) }
    func virtualMachine(_ virtualMachine: VZVirtualMachine, didStopWithError error: Error) {
        print("guest error",error); exit(2)
    }
}

setbuf(stdout, nil)
let folder = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
let config = try configure(folder)
if CommandLine.arguments.contains("--validate") { print("supported"); exit(0) }
guard folder.lastPathComponent.hasPrefix("guest-") else { throw Failure(message:"Need disposable clone") }
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let vm = VZVirtualMachine(configuration: config)
// One borderless display. Only the guest sends pixels and receives input.
let rect = NSRect(x:0, y:0, width:1280, height:800)
let panel = NSPanel(contentRect:rect, styleMask:[.nonactivatingPanel, .borderless],
                    backing:.buffered, defer:false)
panel.isReleasedWhenClosed = false
panel.hidesOnDeactivate = false
panel.hasShadow = false
panel.ignoresMouseEvents = true
panel.title = "MiniSkydive MacArena"
panel.isOpaque = true
panel.backgroundColor = .black
#if PRIVATE_DESKTOP
// Keep the VM render surface below the wallpaper, even when the controller
// preview is hidden. Only this private build is selected by the desk runner.
panel.level = NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.desktopWindow)) - 1)
panel.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
panel.isExcludedFromWindowsMenu = true
panel.animationBehavior = .none
panel.isRestorable = false
#endif
let display = VZVirtualMachineView(frame:rect)
display.automaticallyReconfiguresDisplay = false
display.capturesSystemKeys = false
display.virtualMachine = vm
panel.contentView = display
panel.center()
panel.orderBack(nil)
#if PRIVATE_DESKTOP
guard panel.level.rawValue < Int(CGWindowLevelForKey(.desktopWindow)),
      !panel.isKeyWindow, panel.ignoresMouseEvents, !display.capturesSystemKeys
else { throw Failure(message:"Isolated surface unavailable") }
print("private-surface",panel.windowNumber)
#endif
print("display",panel.windowNumber)
let session = Session()
vm.delegate = session
let stop = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
signal(SIGTERM,SIG_IGN)
stop.setEventHandler {
    if vm.canStop { vm.stop { _ in exit(0) } } else { exit(0) }
}
stop.resume()
vm.start { result in
   switch result {
   case .success: print("booted")
   case .failure(let err): print("boot failure",err); exit(1)
   }
}
app.run()
