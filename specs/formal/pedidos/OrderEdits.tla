---- MODULE OrderEdits ----
EXTENDS Naturals, Sequences

CONSTANT LastRevision
Clients == {"chat", "laptop"}

VARIABLES revision, seen, revokedAt, edits, approved, issues
vars == <<revision, seen, revokedAt, edits, approved, issues>>

Init ==
    /\ revision = 1
    /\ seen = [c \in Clients |-> 0]
    /\ revokedAt = [c \in Clients |-> 0]
    /\ edits = <<>>
    /\ approved = 0
    /\ issues = <<>>

Read(c) ==
    /\ revokedAt[c] = 0
    /\ seen[c] # revision
    /\ seen' = [seen EXCEPT ![c] = revision]
    /\ UNCHANGED <<revision, revokedAt, edits, approved, issues>>

Edit(c) ==
    /\ revokedAt[c] = 0
    /\ seen[c] > 0
    /\ seen[c] = revision
    /\ revision < LastRevision
    /\ revision' = revision + 1
    /\ edits' = Append(edits, [client |-> c, base |-> seen[c]])
    /\ approved' = 0
    /\ UNCHANGED <<seen, revokedAt, issues>>

Revoke(c) ==
    /\ revokedAt[c] = 0
    /\ revokedAt' = [revokedAt EXCEPT ![c] = Len(edits) + 1]
    /\ UNCHANGED <<revision, seen, edits, approved, issues>>

\* A human approves the current revision in the web application.
Approve ==
    /\ approved # revision
    /\ approved' = revision
    /\ UNCHANGED <<revision, seen, revokedAt, edits, issues>>

\* Atomic local reservation of one emission intent, before any network I/O.
Reserve ==
    /\ approved = revision
    /\ \A i \in 1..Len(issues) : issues[i].version # revision
    /\ issues' = Append(issues, [version |-> revision, consent |-> approved])
    /\ UNCHANGED <<revision, seen, revokedAt, edits, approved>>

Work == (\E c \in Clients : Read(c) \/ Edit(c) \/ Revoke(c)) \/ Approve \/ Reserve
Next == Work \/ (~ENABLED Work /\ UNCHANGED vars)

NoLostEdit ==
    /\ revision = Len(edits) + 1
    /\ \A i \in 1..Len(edits) : edits[i].base = i

RevocationRespected ==
    \A i \in 1..Len(edits) :
        LET stop == revokedAt[edits[i].client] IN stop = 0 \/ i < stop

CurrentConsent == approved = 0 \/ approved = revision
OneIntentPerRevision ==
    \A i \in 1..Len(issues) :
        /\ issues[i].version = issues[i].consent
        /\ \A j \in 1..(i-1) : issues[j].version < issues[i].version
====
