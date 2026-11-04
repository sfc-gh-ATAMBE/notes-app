// Local Keychain helper. Secrets travel over stdin/stdout, never process argv.
import Foundation
import Security

func run() -> Int32 {
    let data = FileHandle.standardInput.readDataToEndOfFile()
    guard data.count <= 32768,
          let request = try? JSONSerialization.jsonObject(with: data) as? [String: String],
          let operation = request["operation"], let key = request["key"],
          key.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil else { return 2 }
    let query: [String: Any] = [kSecClass as String: kSecClassGenericPassword,
                              kSecAttrService as String: "com.meeting-notes.resource-secrets",
                              kSecAttrAccount as String: key]
    if operation == "set", let value = request["value"], let secret = value.data(using: .utf8) {
        var status = SecItemUpdate(query as CFDictionary, [kSecValueData as String: secret] as CFDictionary)
        if status == errSecItemNotFound {
            var create = query
            create[kSecValueData as String] = secret
            create[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
            status = SecItemAdd(create as CFDictionary, nil)
        }
        return status == errSecSuccess ? 0 : 3
    }
    if operation == "get" {
        var lookup = query
        lookup[kSecReturnData as String] = true
        lookup[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        guard SecItemCopyMatching(lookup as CFDictionary, &result) == errSecSuccess,
              let secret = result as? Data else { return 3 }
        FileHandle.standardOutput.write(secret)
        return 0
    }
    return 2
}
exit(run())
