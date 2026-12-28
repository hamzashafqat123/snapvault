# 2. Every stored file has its own key, and its offsets are the nonces

**Context.** AES-GCM fails badly if one key ever sees the same nonce twice: whoever has both messages learns about their content and can forge new ones. Backups are the hard case. Several processes write to one repository without talking to each other, they can be killed at any moment, and data stays for years.

**Decision.** The master key never encrypts data. Each pack, index and snapshot file starts with 32 random bytes, and HKDF derives a key for that file alone from the master key, those bytes and the kind of file. Inside a file the nonce of a part is the offset where it starts. Two parts cannot start at the same place and a file is never changed, so a nonce cannot repeat under its key. There is no counter to save and nothing for two processes to agree on.

The random bytes are also the file name. A file under a wrong name, or an index put into the snapshot folder, does not open. Each chunk is sealed together with its kind, codec, size and name as associated data, and after decryption the content is hashed and compared with the name again.

The master key lies in a small key file, sealed with a key that scrypt makes from the password (128 MiB of memory for each guess). Changing the password writes a new key file and deletes the old one. Not one pack is touched.

**Alternatives.**
- *One key and random 96-bit nonces.* Safe up to roughly 2^32 messages, which a large repository of small files can reach over the years.
- *One key and a counter.* A restored or copied repository, or a second process, would use the same numbers again.
- *AES-GCM-SIV*, which survives a repeated nonce. It needs OpenSSL 3.2 below the Python package, which is not everywhere yet.
- *A key derived from the content.* Equal chunks would look equal in every repository.

**Consequences.** Prune has to decrypt and seal again what it moves to another pack, instead of copying it. That is slower, but it also proves each chunk before the old copy is deleted. Whoever once copied an old key file and knows its password can read everything for ever. Only a new repository helps against that.
