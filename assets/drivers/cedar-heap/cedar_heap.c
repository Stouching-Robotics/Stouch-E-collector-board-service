// SPDX-License-Identifier: GPL-2.0
#include <linux/cred.h>
#include <linux/device.h>
#include <linux/dma-buf.h>
#include <linux/highmem.h>
#include <linux/init.h>
#include <linux/kernel.h>
#include <linux/memfd.h>
#include <linux/miscdevice.h>
#include <linux/module.h>
#include <linux/shmem_fs.h>
#include <linux/slab.h>
#include <linux/uaccess.h>
#include <linux/syscalls.h>

static const u32    list_limit = 1024;  /* udmabuf_create_list->count limit */
static const size_t size_limit_mb = 64; /* total dmabuf size, in megabytes  */

struct udmabuf {
	pgoff_t pagecount;
	struct page **pages;
};

static vm_fault_t udmabuf_vm_fault(struct vm_fault *vmf)
{
	struct vm_area_struct *vma = vmf->vma;
	struct udmabuf *ubuf = vma->vm_private_data;

	if (vmf->pgoff >= ubuf->pagecount) return VM_FAULT_SIGBUS;
	vmf->page = ubuf->pages[vmf->pgoff];
	get_page(vmf->page);
	return 0;
}

static const struct vm_operations_struct udmabuf_vm_ops = {
	.fault = udmabuf_vm_fault,
};

static int mmap_udmabuf(struct dma_buf *buf, struct vm_area_struct *vma)
{
	struct udmabuf *ubuf = buf->priv;

	if ((vma->vm_flags & (VM_SHARED | VM_MAYSHARE)) == 0)
		return -EINVAL;

	if (vma->vm_pgoff || vma->vm_end - vma->vm_start > ubuf->pagecount * PAGE_SIZE)
        return -EINVAL;
    vma->vm_page_prot = pgprot_writecombine(vma->vm_page_prot);
    vma->vm_flags |= VM_DONTEXPAND | VM_DONTDUMP;
    vma->vm_ops = &udmabuf_vm_ops;
	vma->vm_private_data = ubuf;
	return 0;
}

static struct sg_table *map_udmabuf(struct dma_buf_attachment *at,
				    enum dma_data_direction direction)
{
	struct udmabuf *ubuf = at->dmabuf->priv;
	struct sg_table *sg;
	int ret;

	sg = kzalloc(sizeof(*sg), GFP_KERNEL);
	if (!sg)
		return ERR_PTR(-ENOMEM);
	ret = sg_alloc_table_from_pages(sg, ubuf->pages, ubuf->pagecount,
					0, ubuf->pagecount << PAGE_SHIFT,
					GFP_KERNEL);
	if (ret < 0)
		goto err;
	ret = dma_map_sg(at->dev, sg->sgl, sg->nents, direction);
	if (!ret) {
		ret = -EINVAL;
		goto err;
	}
	sg->nents = ret;
	return sg;

err:
	sg_free_table(sg);
	kfree(sg);
	return ERR_PTR(ret);
}

static void unmap_udmabuf(struct dma_buf_attachment *at,
			  struct sg_table *sg,
			  enum dma_data_direction direction)
{
	dma_unmap_sg(at->dev, sg->sgl, sg->orig_nents, direction);
	sg_free_table(sg);
	kfree(sg);
}

static void release_udmabuf(struct dma_buf *buf)
{
	struct udmabuf *ubuf = buf->priv;
	pgoff_t pg;

	for (pg = 0; pg < ubuf->pagecount; pg++)
		put_page(ubuf->pages[pg]);
	kfree(ubuf->pages);
	kfree(ubuf);
}

static void *kmap_udmabuf(struct dma_buf *buf, unsigned long page_num)
{
	struct udmabuf *ubuf = buf->priv;
	struct page *page = ubuf->pages[page_num];

	return kmap(page);
}

static void kunmap_udmabuf(struct dma_buf *buf, unsigned long page_num,
			   void *vaddr)
{
	kunmap(vaddr);
}

static const struct dma_buf_ops udmabuf_ops = {
	.map_dma_buf	  = map_udmabuf,
	.unmap_dma_buf	  = unmap_udmabuf,
	.release	  = release_udmabuf,
	.map		  = kmap_udmabuf,
	.unmap		  = kunmap_udmabuf,
	.mmap		  = mmap_udmabuf,
};


/* Private DMA-BUF heap for the stock KICKPI kernel, no fixed physical memory. */
struct heap_alloc { __u64 len; __u32 fd; __u32 fd_flags; __u64 heap_flags; };
#define HEAP_ALLOC _IOWR('H', 0, struct heap_alloc)
static long heap_ioctl(struct file *file, unsigned int cmd, unsigned long arg)
{
    struct heap_alloc req;
    struct udmabuf *u;
    struct dma_buf *buf;
    DEFINE_DMA_BUF_EXPORT_INFO(exp);
    size_t i, count;
    int fd;
    if(cmd != HEAP_ALLOC) return -ENOTTY;
    if(copy_from_user(&req,(void __user *)arg,sizeof(req))) return -EFAULT;
    if(!req.len || req.len > 64*1024*1024 || req.heap_flags ||
       (req.fd_flags & ~(O_CLOEXEC|O_ACCMODE))) return -EINVAL;
    count=DIV_ROUND_UP(req.len,PAGE_SIZE);
    u=kzalloc(sizeof(*u),GFP_KERNEL);
    if(!u) return -ENOMEM;
    u->pages=kcalloc(count,sizeof(*u->pages),GFP_KERNEL);
    if(!u->pages) { kfree(u); return -ENOMEM; }
    for(i=0;i<count;i++) {
        u->pages[i]=alloc_page(GFP_KERNEL|__GFP_ZERO);
        if(!u->pages[i]) goto err;
        u->pagecount++;
    }
    exp.ops=&udmabuf_ops; exp.size=count*PAGE_SIZE; exp.flags=O_RDWR; exp.priv=u;
    buf=dma_buf_export(&exp);
    if(IS_ERR(buf)) goto err;
    fd=dma_buf_fd(buf,req.fd_flags);
    if(fd<0) { dma_buf_put(buf); return fd; }
    req.fd=fd;
    if(copy_to_user((void __user *)arg,&req,sizeof(req))) { ksys_close(fd); return -EFAULT; }
    return 0;
err:
    for(i=0;i<u->pagecount;i++) __free_page(u->pages[i]);
    kfree(u->pages); kfree(u); return -ENOMEM;
}
static const struct file_operations heap_fops={
    .owner=THIS_MODULE,.unlocked_ioctl=heap_ioctl,
#ifdef CONFIG_COMPAT
    .compat_ioctl=heap_ioctl,
#endif
};
static struct miscdevice heap_dev={.minor=MISC_DYNAMIC_MINOR,.name="cedar_heap",.fops=&heap_fops,.mode=0600};
static int __init heap_init(void) { return misc_register(&heap_dev); }
static void __exit heap_exit(void) { misc_deregister(&heap_dev); }
module_init(heap_init);
module_exit(heap_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("DMA-BUF allocator for Cedar on KICKPI 5.4, derived from Linux udmabuf");
