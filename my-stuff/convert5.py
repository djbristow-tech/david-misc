#!/usr/bin/env python3

import sys
import os
import optparse
import glob
import subprocess

# This list contains all of the compression formats that I have access to
# For each format:
#	Options:
#		pretty name, short arg, long arg
#	Raw extension
#	How to uncompress (name of compression utility, arg to tell it to
#		decompress)
#	How to compress (name of compression utility, arg to tell it to
#		compress with max compression)
#	How to test (name of compression utility, arg to tell it to test)
#
# note: prog test essentially runs "prog -t <file" to make sure that
# weird filenames work.

gz = {"name":"gzip",
      "short_opt":"-g",
      "long_opt":"--gzip",
      "ext":".gz",
      "from":("gzip","-d"),
      "to":("gzip","-9"),
      "test":("gzip","-t")
      }
bz2 = {"name":"bzip2",
       "short_opt":"-b",
       "long_opt":"--bzip2",
       "ext":".bz2",
       "from":("bzip2","-d"),
       "to":("bzip2","-9"),
       "test":("bzip2","-t")
       }
lzma = {"name":"lzma",
        "short_opt":"-l",
        "long_opt":"--lzma",
        "ext":".lzma",
        "from":("lzma", "-d"),
        "to":("lzma","-9"),
        "test":("lzma", "-t")
        }
xz = {"name":"xz",
      "short_opt":"-x",
      "long_opt":"--xz",
      "ext":".xz",
      "from":("xz", "-d"),
      "to":("xz", "-9"),
      "test":("xz", "-t")
      }

cpdict = {"gz":gz, "bz2":bz2, "lzma":lzma, "xz":xz}

def status(str):
    sys.stdout.write(str)
    sys.stdout.flush()

def switch_name(name, which):
    return os.path.splitext(name)[0]+cpdict[which]["ext"]

def check_archive(file, ftype):
    testfile = open(file, "rb")
    result = subprocess.call(cpdict[ftype]["test"],
                             stdin=testfile)
    testfile.close()
    return result

def convert_archive(file, ftype, which):
    oldname = file
    newname = switch_name(file, which)

    if os.path.exists(newname):
        status("[output file exists, skipping]\n")
        return -1

    oldfile = open(oldname, "rb")
    newfile = open(newname, "wb")

    fromproc = subprocess.Popen(cpdict[ftype]["from"],
                                stdin=oldfile,
                                stdout=subprocess.PIPE)
    toproc = subprocess.Popen(cpdict[which]["to"],
                              stdin=fromproc.stdout,
                              stdout=newfile)

    result = toproc.wait()
    ostat = oldfile.close()
    nstat = newfile.close()

    if ostat != None or nstat != None:
        status("[close error, skipping]\n")
        return -1

    if result != 0:
        status("[error converting, skipping]\n")

    return result

def work_on_file(name, ftype):

    if name[:2] == "./" or name[:2] == ".\\":
        name = name[2:]

    status(name + ": test, ")
    result = check_archive(name, ftype)
    if result:
        status("[test failed, skipping]\n")
        return

    status("convert, ")
    result = convert_archive(name, ftype, newformat)
    if result:
        # error printed in sub
        return

    status("test, ")
    newname = switch_name(name, newformat)
    result = check_archive(newname, newformat)
    if result:
        status("[new archive test bad, skipping]\n")
        return

    status("delete, ")
    status("[not yet], ")
    # os.unlink(name)
    status("done.\n")
    return

def walker(arg, dirname, fnames):
    for f in fnames:
        nf = dirname + "/" + f
        for k,v in cpdict.items():
            if k != newformat:
                extension = os.path.splitext(nf)[1]
                if extension == v['ext']:
                    work_on_file(nf, k)

# -- Main routine --

usage = "usage: %prog [options] [paths...]"
parser = optparse.OptionParser(usage=usage)
for k,v in cpdict.items():
    parser.add_option(v["short_opt"],v["long_opt"], dest="which",
                      help="Convert files to "+v["name"]+" format",
                      action="store_const", const=k)

(options, args) = parser.parse_args()

newformat = options.which

if newformat == None:
    print("You must choose a compression format")
    parser.print_help()
    sys.exit(1)

if args == []:
    args = ["."]

# os.path.walk() is gone in Python 3; os.walk() gives each directory and
# the files in it (os.path.walk also listed subdirectories with the files)
for d in args:
    for dirname, dirnames, fnames in os.walk(d):
        walker(None, dirname, fnames)
